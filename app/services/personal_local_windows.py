"""Read-only Windows account/path boundary. No issuer, keys or provisioning.

Native observations and explicit fixture observations never share authority.
Short handle custody protects each observation, not later arbitrary path IO.
"""
from dataclasses import dataclass,asdict
import os
from pathlib import Path
import re
import threading

from app.services.personal_local_trial import canonical,_TrialState,_ISSUED,_ISSUED_LOCK
from app.smoke.paths import normalized_absolute
import weakref


@dataclass(frozen=True,repr=False)
class PathFact:
    path: str
    identity: tuple
    directory: bool
    links: int=1
    reparse: bool=False
    delete_pending: bool=False
    owner: str|None=None
    dacl: str|None=None


@dataclass(frozen=True,repr=False)
class TreeFact:
    objects: tuple
    missing: str|None=None


class _WindowsReadAPI:
    """All native entry is deferred until an explicit read. No writes."""
    def _privacy(self):
        from app.services.emergency_files import WindowsPrivacy
        privacy=WindowsPrivacy(strict_release=True)
        import ctypes as c
        from ctypes import wintypes as w
        from app.services.fresh_private_directory import _hold_unknown
        k,a=privacy.k,privacy.a
        k.GetCurrentThread.restype=w.HANDLE
        a.OpenThreadToken.argtypes=[w.HANDLE,w.DWORD,w.BOOL,c.POINTER(w.HANDLE)]
        a.OpenThreadToken.restype=w.BOOL
        token=w.HANDLE()
        try:opened=a.OpenThreadToken(k.GetCurrentThread(),8,True,c.byref(token))
        except BaseException:_hold_unknown()
        error=c.get_last_error()
        if token:privacy._close(token)
        if opened or token or error!=1008:raise OSError('impersonation or token observation UNKNOWN')
        return privacy

    def sid(self):return self._privacy().sid

    def local_appdata(self):
        self._privacy()  # Refuse thread impersonation before account-relative API.
        from app.smoke.windows_user_paths import windows_local_appdata
        return windows_local_appdata()

    def tree(self,path,*,directory,allow_missing=False):
        import ctypes as c
        from ctypes import wintypes as w
        from app.services.fresh_private_directory import _facts,_close,_hold_unknown
        privacy=self._privacy();k=privacy.k
        k.CreateFileW.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE]
        k.CreateFileW.restype=w.HANDLE
        k.GetFileInformationByHandleEx.argtypes=[w.HANDLE,c.c_int,w.LPVOID,w.DWORD]
        k.GetFinalPathNameByHandleW.argtypes=[w.HANDLE,w.LPWSTR,w.DWORD,w.DWORD]
        from app.services.emergency_files import _native_path
        handles=[];facts=[];missing=None
        try:
            for item in (*reversed(path.parents),path):
                is_directory=item!=path or directory
                try:handle=k.CreateFileW(_native_path(item),0x20081,3,None,3,0x02200000,None)
                except BaseException:_hold_unknown()
                if handle in (None,w.HANDLE(-1).value):
                    error=c.get_last_error()
                    if allow_missing and error in (2,3):missing=str(item);break
                    raise OSError('Windows path observation unavailable')
                handle=w.HANDLE(handle);handles.append((handle,item,is_directory))
                key=_facts(k,handle,item) if is_directory else _file_facts(k,handle,item)
                facts.append(PathFact(str(item),(key[0],key[1].hex()),is_directory))
            if not handles:raise OSError('Windows ancestor observation unavailable')
            owner,dacl=_security(privacy,handles[-1][0])
            from dataclasses import replace
            facts[-1]=replace(facts[-1],owner=owner,dacl=dacl)
            # The same handles and canonical identities are checked before
            # return while ancestor rename/delete sharing is still denied.
            for (handle,item,is_dir),fact in zip(handles,facts):
                key=_facts(k,handle,item) if is_dir else _file_facts(k,handle,item)
                if fact.identity!=(key[0],key[1].hex()):raise OSError('Windows path changed')
            return TreeFact(tuple(facts),missing)
        finally:
            for handle,_,_ in reversed(handles):_close(k,handle)


def _file_facts(kernel,handle,path):
    import ctypes as c
    from app.services.fresh_private_directory import AttributeTag,FileId,FileStandard
    attrs,key,standard=AttributeTag(),FileId(),FileStandard()
    for kind,value in ((9,attrs),(18,key),(1,standard)):
        if not kernel.GetFileInformationByHandleEx(handle,kind,c.byref(value),c.sizeof(value)):
            raise OSError('Windows file identity unavailable')
    if (attrs.attributes&0x410 or standard.directory or standard.links!=1 or standard.delete_pending
            or not key.volume or not any(key.identifier)):raise OSError('ambiguous Windows file')
    name=c.create_unicode_buffer(32768)
    size=kernel.GetFinalPathNameByHandleW(handle,name,len(name),0)
    if (not 0<size<len(name) or not re.match(r'^\\\\\?\\[A-Za-z]:\\',name.value)
            or Path(name.value[4:])!=path):raise OSError('Windows file path changed')
    return key.volume,bytes(key.identifier)


def _security(privacy,handle):
    import ctypes as c
    from ctypes import wintypes as w
    sd,owner=w.LPVOID(),w.LPVOID();owner_text,text=w.LPWSTR(),w.LPWSTR()
    try:
        if privacy._owned_native(privacy.a.GetSecurityInfo,handle,1,5,c.byref(owner),None,None,None,c.byref(sd)):
            raise OSError('Windows owner/ACL unavailable')
        if not owner or not sd:raise OSError('Windows owner/ACL UNKNOWN')
        if not privacy._owned_native(privacy.a.ConvertSidToStringSidW,owner,c.byref(owner_text)):
            raise OSError('Windows owner SID unavailable')
        if not privacy._owned_native(privacy.a.ConvertSecurityDescriptorToStringSecurityDescriptorW,
                sd,1,4,c.byref(text),None):raise OSError('Windows DACL unavailable')
        if not owner_text or not text:raise OSError('Windows owner/ACL UNKNOWN')
        return owner_text.value,text.value
    finally:
        privacy._free(text);privacy._free(owner_text);privacy._free(sd)


class WindowsConsentObserver:
    def __init__(self,*args,**kwargs):raise ValueError('explicit Windows observer factory required')

    @classmethod
    def native(cls):
        if os.name!='nt':raise OSError('Windows required')
        return cls._new(_WindowsReadAPI(),'native-read-only')

    @classmethod
    def fixture(cls,api):
        # Explicit fixture trust only, no native symbol/OS account query here.
        if isinstance(api,(_WindowsReadAPI,WindowsConsentObserver)):
            raise ValueError('native observer/API cannot supply fixture authority')
        fixture=normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
        result=cls._new(api,'fixture');result._state['fixture']=fixture
        result.snapshot()
        return result

    @classmethod
    def _new(cls,api,realm):
        result=object.__new__(cls);result._lock=threading.RLock()
        result._state=_TrialState(api=api,realm=realm,binding=None,identities={},revoked=False)
        with _ISSUED_LOCK:_ISSUED[result]=weakref.ref(result._state)
        return result

    def _registered(self):
        with _ISSUED_LOCK:
            ref=_ISSUED.get(self)
            return type(self) is WindowsConsentObserver and ref is not None and ref() is self._state

    def snapshot(self):
        with self._lock:
            try:
                if not self._registered() or self._state['revoked']:raise ValueError('Windows observation revoked')
                api=self._state['api'];sid=api.sid()
                if type(sid) is not str or re.fullmatch(r'S-1-5-21-\d+-\d+-\d+-\d+',sid) is None:
                    raise ValueError('Windows account SID refused')
                local=normalized_absolute(api.local_appdata())
                if self._state['realm']=='fixture':
                    root=self._state['fixture']
                    if local==root or not local.is_relative_to(root):raise ValueError('fixture known-folder refused')
                facts=self._tree(local,directory=True,private=False,sid=sid)
                binding=canonical(dict(sid=sid,local=str(local),ancestors=[asdict(f) for f in facts.objects]))
                if self._state['binding'] is None:self._state['binding']=binding
                elif binding!=self._state['binding']:raise ValueError('Windows account/known-folder changed')
                return sid,local,binding
            except Exception:
                self._state['revoked']=True
                raise

    def _tree(self,path,*,directory,private,sid,allow_missing=False):
        facts=self._state['api'].tree(path,directory=directory,allow_missing=allow_missing)
        expected=tuple(str(p) for p in (*reversed(path.parents),path))
        if type(facts) is not TreeFact or type(facts.objects) is not tuple or not facts.objects:
            raise ValueError('Windows path facts UNKNOWN')
        objects=facts.objects
        if len(objects)>len(expected) or tuple(f.path for f in objects)!=expected[:len(objects)]:
            raise ValueError('Windows ancestry mismatch')
        if facts.missing is not None:
            if not allow_missing or len(objects)>=len(expected) or facts.missing!=expected[len(objects)]:
                raise ValueError('Windows missing path refused')
        elif len(objects)!=len(expected):raise ValueError('Windows path incomplete')
        for index,fact in enumerate(objects):
            is_dir=index<len(expected)-1 or directory
            if (type(fact) is not PathFact or type(fact.directory) is not bool or fact.directory!=is_dir
                    or type(fact.links) is not int or fact.links!=1 or fact.reparse is not False
                    or fact.delete_pending is not False or type(fact.identity) is not tuple or len(fact.identity)!=2
                    or type(fact.identity[0]) is not int or fact.identity[0]<=0
                    or type(fact.identity[1]) is not str or re.fullmatch('[0-9a-f]{32}',fact.identity[1]) is None
                    or fact.identity[1]=='0'*32):raise ValueError('Windows path identity refused')
            old=self._state['identities'].setdefault(fact.path,fact.identity)
            if old!=fact.identity:raise ValueError('Windows object replaced')
        if objects[-1].owner!=sid:raise ValueError('Windows owner mismatch')
        if private:
            from app.services.emergency_files import check_private_dacl
            check_private_dacl(sid,objects[-1].dacl,directory=objects[-1].directory)
        return facts

    def check(self,path,*,directory,allow_missing=False):
        with self._lock:
            try:
                sid,local,_=self.snapshot()
                from app.services.personal_local_consent import namespace_path
                path=normalized_absolute(path);base=namespace_path(local)
                if path!=base.parent and path!=base and not path.is_relative_to(base):
                    raise ValueError('outside fixed Windows namespace')
                return self._tree(path,directory=directory,private=True,sid=sid,allow_missing=allow_missing)
            except Exception:
                self._state['revoked']=True
                raise


def require_fixture(observer):
    if (type(observer) is not WindowsConsentObserver or not observer._registered()
            or observer._state['realm']!='fixture'):raise ValueError('registered fixture OS observer required')
    return observer
