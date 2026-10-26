"""Exact privacy class AST with in-memory APIs; no SID/ACL native IO."""
import ast
import ctypes as c
from ctypes import wintypes as w
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import fresh_private_directory as fresh
from app.services.emergency_files import check_private_dacl

SID='S-1-5-21-100-200-300-1001'


class Model:
    def __init__(self):
        self.events=[];self.fault=None;self.failure='return';self.published=True
        self.k=SimpleNamespace(**{n:Mock(side_effect=f) for n,f in {
            'GetCurrentProcess':lambda:1,'LocalFree':self.free,'CloseHandle':self.close}.items()})
        self.a=SimpleNamespace(**{n:Mock(side_effect=f) for n,f in {
            'OpenProcessToken':self.token,'GetTokenInformation':self.info,'ConvertSidToStringSidW':self.sid,
            'GetNamedSecurityInfoW':self.acl,'GetSecurityInfo':self.acl,
            'ConvertSecurityDescriptorToStringSecurityDescriptorW':self.sddl,
            'ConvertStringSecurityDescriptorToSecurityDescriptorW':lambda *a:True}.items()})
        fake_c=SimpleNamespace(**{n:getattr(c,n) for n in ('POINTER','byref','c_int','cast','create_string_buffer')},
            WinDLL=lambda n,**_:self.k if n=='kernel32' else self.a)
        fake_path=SimpleNamespace(stat=lambda **_:SimpleNamespace(st_nlink=1),is_dir=lambda:True)
        tree=ast.parse((Path(__file__).resolve().parents[1]/'app/services/emergency_files.py').read_text(encoding='utf-8'))
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='WindowsPrivacy')
        namespace=dict(os=SimpleNamespace(name='nt'),ctypes=fake_c,w=w,Path=lambda _:fake_path,
            _native_path=lambda p:p,_reject_reparse_components=lambda _:None,check_private_dacl=check_private_dacl)
        exec(compile(ast.Module(body=[cls],type_ignores=[]),'exact-privacy-class-ast','exec'),namespace)
        self.Privacy=namespace['WindowsPrivacy']

    def acquire(self,kind,output,value):
        self.events.append(kind)
        if self.fault==kind and not self.published:raise KeyboardInterrupt('synthetic return loss')
        output._obj.value=value
        if self.fault==kind:raise KeyboardInterrupt('synthetic return loss')

    def token(self,process,access,output):
        self.acquire('token',output,100);return True

    def info(self,token,kind,buffer,size,required):
        if buffer is None:required._obj.value=c.sizeof(c.c_void_p);return False
        self.events.append('token-info')
        if self.fault=='token-info':raise KeyboardInterrupt('synthetic return loss')
        c.cast(buffer,c.POINTER(c.c_void_p))[0]=123;return True

    def sid(self,pointer,output):
        self.acquire('sid',output,SID);return True

    def acl(self,*args):
        self.acquire('acl',args[-1],900);return 0

    def sddl(self,descriptor,revision,fields,output,size):
        self.acquire('sddl',output,f'D:P(A;OICI;FA;;;{SID})(A;OICI;FA;;;SY)');return True

    def free(self,pointer):
        value=pointer.value
        name='free-sid' if value==SID else 'free-acl' if value==900 else 'free-sddl'
        self.events.append(name)
        if self.fault==name:
            if self.failure=='exception':raise OSError('synthetic release return loss')
            return 900
        return None

    def close(self,handle):
        assert handle.value==100
        self.events.append('close-token')
        if self.fault=='close-token':
            if self.failure=='exception':raise OSError('synthetic close return loss')
            return False
        return True


def test_strict_privacy_reuses_checked_release_and_refuses_adopting_directory():
    m=Model();p=m.Privacy(strict_release=True);p.check('synthetic',directory=True)
    assert p.sid==SID and m.k.LocalFree.restype is w.HLOCAL
    assert m.a.GetSecurityInfo.argtypes[0] is w.HANDLE  # configured without fresh creation
    assert m.events==['token','token-info','sid','free-sid','close-token','acl','sddl','free-sddl','free-acl']
    with pytest.raises(OSError,match='exclusive private creation required'):p.directory('synthetic')


@pytest.mark.parametrize('fault',['free-sid','close-token','free-sddl','free-acl'])
@pytest.mark.parametrize('failure',['return','exception'])
def test_strict_release_unknown_retains_caller_without_second_release(monkeypatch,fault,failure):
    m=Model();p=None
    if fault in {'free-sddl','free-acl'}:p=m.Privacy(strict_release=True)
    before=len(m.events);m.fault=fault;m.failure=failure
    class Escape(BaseException):pass
    def hold():
        assert m.events[-1]==fault and m.events[before:].count(fault)==1
        frames=inspect.stack()
        assert any(x.function in {'__init__','check'} and isinstance(x.frame.f_locals.get('self'),m.Privacy)
                   for x in frames if x.filename=='exact-privacy-class-ast')
        if fault=='free-sid':assert 'close-token' not in m.events
        raise Escape()
    monkeypatch.setattr(fresh,'_hold_unknown',hold)
    with pytest.raises(Escape):
        if p is None:m.Privacy(strict_release=True)
        else:p.check('synthetic',directory=True)


@pytest.mark.parametrize('fault',['token','token-info','sid','acl','sddl'])
@pytest.mark.parametrize('published',[False,True])
def test_strict_acquisition_return_loss_keeps_exact_frame_and_buffers(monkeypatch,fault,published):
    m=Model();p=m.Privacy(strict_release=True) if fault in {'acl','sddl'} else None
    before=len(m.events);m.fault=fault;m.published=published
    class Escape(BaseException):pass
    def hold():
        assert m.events[-1]==fault and not any(x.startswith(('free-','close-')) for x in m.events[before:])
        frames=[x.frame for x in inspect.stack() if x.filename=='exact-privacy-class-ast']
        owner=next(x for x in frames if x.f_code.co_name in {'__init__','check'})
        assert ('token' if p is None else 'sd') in owner.f_locals
        if fault in {'token-info','sid'}:assert 'buf' in owner.f_locals
        raise Escape()
    monkeypatch.setattr(fresh,'_hold_unknown',hold)
    with pytest.raises(Escape):
        if p is None:m.Privacy(strict_release=True)
        else:p.check('synthetic',directory=True)


def test_legacy_default_release_behavior_is_not_changed_by_opt_in():
    m=Model();p=m.Privacy();m.fault='free-acl'
    p.check('synthetic',directory=True)
    assert m.events.count('free-acl')==1 and p._strict_release is False
