"""Execute production read functions against fake DLLs, not the real OS."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from app.services import personal_local_windows as windows
from app.services import fresh_private_directory as fresh
from app.smoke import windows_user_paths as paths
from synthetic_windows_privacy import SYNTHETIC_SID as SID


@pytest.mark.parametrize('fault',['none','hresult','empty','exception','free'])
def test_exact_known_folder_native_call_has_no_create_or_env_fallback(tmp_path,monkeypatch,fault):
    local=tmp_path/'os-local';local.mkdir();events=[]
    def query(guid,flags,token,pointer):
        assert flags==0x4000 and token is None
        assert bytes(guid._obj)==bytes.fromhex('8527b3f1ba6fcf4f9d557b8e7f157091')
        events.append('query')
        if fault!='empty':pointer._obj.value=str(local)
        if fault=='exception':raise KeyboardInterrupt('synthetic return loss')
        return 1 if fault=='hresult' else 0
    def free(pointer):
        events.append('free')
        if fault=='free':raise OSError('synthetic free return loss')
    shell=SimpleNamespace(SHGetKnownFolderPath=Mock(side_effect=query))
    ole=SimpleNamespace(CoTaskMemFree=Mock(side_effect=free))
    def dll(name,**options):
        assert options['winmode']==0x800
        return shell if name=='shell32.dll' else ole
    monkeypatch.setattr(c,'WinDLL',dll)
    monkeypatch.setenv('LOCALAPPDATA',str(tmp_path/'not-trusted'))
    class Unknown(BaseException):pass
    def hold():
        assert events.count('query')==1 and events.count('free')<=1
        raise Unknown()
    monkeypatch.setattr(fresh,'_hold_unknown',hold)
    if fault in {'exception','free'}:
        with pytest.raises(Unknown):paths.windows_local_appdata()
    elif fault!='none':
        with pytest.raises(ValueError):paths.windows_local_appdata()
    else:assert paths.windows_local_appdata()==local
    assert events.count('free')==(0 if fault in {'empty','exception'} else 1)
    assert not (tmp_path/'not-trusted').exists()


@pytest.mark.parametrize('fault',['none','impersonation','token-error'])
def test_process_sid_reuses_strict_privacy_and_rejects_thread_token(monkeypatch,fault):
    from test_strict_windows_privacy import Model
    from app.services import emergency_files
    model=Model()
    model.k.GetCurrentThread=Mock(return_value=7)
    def token(thread,access,open_as_self,output):
        assert (thread,access,open_as_self)==(7,8,True)
        if fault=='impersonation':output._obj.value=100;return True
        return False
    model.a.OpenThreadToken=Mock(side_effect=token)
    monkeypatch.setattr(c,'get_last_error',lambda:5 if fault=='token-error' else 1008)
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',model.Privacy)
    if fault=='none':assert windows._WindowsReadAPI().sid()==SID
    else:
        with pytest.raises(OSError):windows._WindowsReadAPI().sid()
    assert model.events.count('close-token')==(2 if fault=='impersonation' else 1)


class HandleModel:
    def __init__(self,path,directory):
        self.path=path;self.directory=directory;self.opened={};self.closed=[];self.events=[];self.fault=None;self.ids=0
        self.k=SimpleNamespace(**{name:Mock(side_effect=fn) for name,fn in {
            'CreateFileW':self.open,'GetFileInformationByHandleEx':self.info,
            'GetFinalPathNameByHandleW':self.name,'CloseHandle':self.close}.items()})
        self.a=SimpleNamespace(**{name:Mock(side_effect=fn) for name,fn in {
            'GetSecurityInfo':self.security,'ConvertSidToStringSidW':self.sid,
            'ConvertSecurityDescriptorToStringSecurityDescriptorW':self.sddl}.items()})
        self.privacy=SimpleNamespace(k=self.k,a=self.a,sid=SID,_owned_native=lambda fn,*args:fn(*args),
            _free=lambda value:self.events.append(('free',bool(value))))

    def open(self,path,access,share,sa,disposition,flags,template):
        assert access==0x20081 and share==3 and sa is None and disposition==3 and flags==0x02200000
        path=Path(path[4:])
        if self.fault=='missing' and path==self.path:return w.HANDLE(-1).value
        number=len(self.opened)+1;self.opened[number]=path;return number

    def info(self,handle,kind,output,size):
        value=output._obj;path=self.opened[handle.value]
        is_dir=path!=self.path or self.directory
        if kind==9:value.attributes=(0x10 if is_dir else 0)|(0x400 if self.fault=='reparse' else 0)
        elif kind==18:
            self.ids+=1
            value.volume=1;value.identifier[0]=handle.value+(1 if self.fault=='swap' and self.ids>len(path.parents)+1 else 0)
        else:
            value.links=2 if self.fault=='links' else 1;value.directory=is_dir;value.delete_pending=0
        return True

    def name(self,handle,buffer,size,flags):
        buffer.value='\\\\?\\'+str(self.opened[handle.value])
        if self.fault=='canonical':buffer.value='\\\\?\\C:\\different'
        return len(buffer.value)

    def security(self,handle,kind,fields,owner,group,dacl,sacl,descriptor):
        assert fields==5 and kind==1
        owner._obj.value=11;descriptor._obj.value=12;self.events.append(('security',handle.value));return 0

    def sid(self,pointer,text):text._obj.value=SID;return self.fault!='sid'

    def sddl(self,descriptor,revision,fields,text,size):
        assert fields==4
        flags='OICI' if self.directory else 'ID';prefix='D:P' if self.directory else 'D:AI'
        text._obj.value=f'{prefix}(A;{flags};FA;;;{SID})(A;{flags};FA;;;SY)';return True

    def close(self,handle):self.closed.append(handle.value);return self.fault!='close'


@pytest.mark.parametrize('directory',[False,True])
@pytest.mark.parametrize('fault',['none','reparse','links','canonical','sid','missing','swap'])
def test_exact_native_path_and_owner_reads_keep_handles_until_checked(tmp_path,monkeypatch,directory,fault):
    path=tmp_path/'leaf';model=HandleModel(path,directory);model.fault=fault
    monkeypatch.setattr(windows._WindowsReadAPI,'_privacy',lambda *_:model.privacy)
    monkeypatch.setattr(c,'get_last_error',lambda:2)
    api=windows._WindowsReadAPI()
    if fault in {'none','missing'}:
        facts=api.tree(path,directory=directory,allow_missing=fault=='missing')
        assert facts.objects[-1].owner==SID
        assert (facts.missing==str(path))==(fault=='missing')
    else:
        with pytest.raises(OSError):api.tree(path,directory=directory)
    assert model.closed==list(reversed(model.opened))
    if fault in {'none','missing'}:assert model.events[0][0]=='security'


def test_native_close_unknown_keeps_exact_ancestor_custody(tmp_path,monkeypatch):
    import inspect
    path=tmp_path/'leaf';model=HandleModel(path,True);model.fault='close'
    monkeypatch.setattr(windows._WindowsReadAPI,'_privacy',lambda *_:model.privacy)
    class Unknown(BaseException):pass
    def hold():
        frame=next(x.frame for x in inspect.stack() if x.function=='tree')
        assert len(frame.f_locals['handles'])==len(model.opened)
        assert model.closed==[max(model.opened)]
        raise Unknown()
    monkeypatch.setattr(fresh,'_hold_unknown',hold)
    with pytest.raises(Unknown):windows._WindowsReadAPI().tree(path,directory=True)
    assert model.closed==[max(model.opened)]  # No second close or normal success.
