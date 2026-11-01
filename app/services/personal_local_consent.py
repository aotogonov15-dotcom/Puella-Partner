"""Personal Local consent/namespace rehearsal. All production entrances CLOSED.

OS-account identification is not proof against hostile same-SID code. Native
read-only observations are separate from fixture consent. No keys or real grants.
"""
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import threading
import time
import weakref

from app.services.personal_local_trial import canonical,_ISSUED,_ISSUED_LOCK,_TrialState
from app.smoke.authority import OfflineAuthority,identity
from app.smoke.paths import normalized_absolute,check_path

SUFFIX=('PuellaPartnerRealTTSAuthority','v1')
KIND='personal-local-consent-fixture-v1'


def production_environment(*args,**kwargs):
    raise ValueError('production consent source is CLOSED')


def provision_production_namespace(*args,**kwargs):
    raise ValueError('production namespace provisioning is CLOSED')


def read_production_bootstrap_key(*args,**kwargs):
    raise ValueError('production key access is CLOSED')


def confirm_production(*args,**kwargs):
    raise ValueError('production consent is CLOSED')


def namespace_path(known_local):
    """Pure suffix policy; caller must be the trusted known-folder observer."""
    return normalized_absolute(known_local).joinpath(*SUFFIX)


def _registered(value,cls):
    if type(value) is not cls:return False
    with _ISSUED_LOCK:
        ref=_ISSUED.get(value)
        return ref is not None and ref() is value._state


def _register(value):
    with _ISSUED_LOCK:_ISSUED[value]=weakref.ref(value._state)
    return value


class SyntheticConsentEnvironment:
    """Explicit fixture observer and fake human, never a real provider."""
    def __init__(self,*args,**kwargs):raise ValueError('fixture observer required')

    @classmethod
    def fixture(cls,known_local,privacy,*,commit,sid,clock=time.monotonic):
        fixture=normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
        local=normalized_absolute(known_local)
        if (local==fixture or not local.is_relative_to(fixture) or not local.is_dir()
                or re.fullmatch('[0-9a-f]{40}',commit) is None
                or type(sid) is not str or re.fullmatch(r'S-1-5-21-\d+-\d+-\d+-\d+',sid) is None
                or privacy.sid!=sid):raise ValueError('guarded synthetic observations required')
        result=object.__new__(cls);result._lock=threading.RLock()
        result._state=_TrialState(local=local,privacy=privacy,sid=sid,commit=commit,clock=clock,
            interactive=True,decision='approve',unknown=False,security={},displays=[],after_display=None,
            windows=None,windows_binding=None)
        return _register(result)

    @classmethod
    def from_windows_fixture(cls,observer,privacy,*,commit,clock=time.monotonic):
        from app.services.personal_local_windows import require_fixture
        observer=require_fixture(observer)  # Reject native before any OS read.
        sid,local,binding=observer.snapshot()
        result=cls.fixture(local,privacy,commit=commit,sid=sid,clock=clock)
        result._state.update(windows=observer,windows_binding=binding)
        return result

    def change(self,**values):
        if set(values)-{'sid','commit','interactive','decision','unknown','after_display'}:
            raise ValueError('unknown synthetic observation')
        with self._lock:self._state.update(values)

    def security_fault(self,path,**values):
        if set(values)-{'owner','dacl','reparse'}:raise ValueError('unknown synthetic security fact')
        with self._lock:self._state['security'][Path(path)]=dict(values)

    def observe(self):
        if not _registered(self,SyntheticConsentEnvironment) or self._state['unknown']:
            raise ValueError('synthetic observation UNKNOWN')
        if self._state['windows'] is not None:
            sid,local,binding=self._state['windows'].snapshot()
            if (sid!=self._state['sid'] or local!=self._state['local']
                    or binding!=self._state['windows_binding']):
                self._state['unknown']=True
                raise ValueError('OS observation does not match consent')
        return self._state['commit'],self._state['sid']

    def security(self,path,*,directory,allow_missing=False):
        """Model owner/DACL/ancestor-reparse; do not claim native ACL efficacy."""
        self.observe();path=Path(path)
        for ancestor in (*path.parents,path):
            if self._state['security'].get(ancestor,{}).get('reparse'):
                raise ValueError('synthetic alias refused')
        fact=self._state['security'].get(path,{})
        sid=self._state['privacy'].sid
        if self._state['sid']!=sid or fact.get('owner',sid)!=sid:
            raise ValueError('source owner/SID mismatch')
        flags='OICI' if directory else 'ID'
        prefix='D:P' if directory else 'D:AI'
        dacl=fact.get('dacl',f'{prefix}(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)')
        from app.services.emergency_files import check_private_dacl
        check_private_dacl(sid,dacl,directory=directory)
        if self._state['windows'] is not None:
            self._state['windows'].check(path,directory=directory,allow_missing=allow_missing)


class ConsentNamespace:
    def __init__(self,*args,**kwargs):raise ValueError('fixture namespace factory required')

    @classmethod
    def _allocate(cls,environment,namespace_id):
        if not _registered(environment,SyntheticConsentEnvironment):raise ValueError('registered observer required')
        environment.observe()
        if re.fullmatch('[0-9a-f]{32}',namespace_id) is None:raise ValueError('namespace identity refused')
        result=object.__new__(cls);result._lock=environment._lock
        result._state=_TrialState(environment=environment,path=namespace_path(environment._state['local']),
            namespace_id=namespace_id,sid=environment._state['sid'],revoked=False,ready_bytes=None)
        _register(result)
        from app.services.personal_local_source import _SourceAuthority
        class Authority(_SourceAuthority):
            kind=KIND
            _base_kind=KIND
            @classmethod
            def _root(authority):return result.path/'consumption'
            @classmethod
            def _base_extra(authority):
                return dict(consent_namespace=dict(namespace_id=namespace_id,sid=result._state['sid'],path=str(result.path)))
            @classmethod
            def _new_base(authority,base):return environment._state['privacy'].fresh_directory(base)
        result._authority=Authority
        return result

    @property
    def path(self):return self._state['path']

    @classmethod
    def provision_fixture(cls,environment):
        result=cls._allocate(environment,secrets.token_hex(16))
        with result._lock,ExitStack() as stack:
            privacy=environment._state['privacy']
            # Explicit new namespace only; no adoption, repair or auto-create.
            stack.enter_context(privacy.fresh_directory(result.path.parent))
            stack.enter_context(privacy.fresh_directory(result.path))
            result._authority.provision_new()  # Existing registry/schema/writer.
            result.validate(require_ready=False)
        # Only after all original private creation scopes have returned. Their
        # UNKNOWN must never be upgraded by a marker written inside the scope.
        from app.smoke.budget import RequestBudget
        RequestBudget._publish(result.path/'namespace-ready.json',result._ready())
        result.validate()
        return result

    def _ready(self):
        return dict(kind=KIND,namespace_id=self._state['namespace_id'],sid=self._state['sid'],
            path=str(self.path),parent_identity=identity(self.path.parent),identity=identity(self.path))

    @classmethod
    def reopen_fixture(cls,environment):
        if not _registered(environment,SyntheticConsentEnvironment):raise ValueError('registered observer required')
        path=namespace_path(environment._state['local'])/'consumption/authority.json'
        check_path(path)
        if path.stat().st_size>4096:raise ValueError('namespace marker refused')
        data=json.loads(path.read_bytes())['consent_namespace']
        result=cls._allocate(environment,data['namespace_id'])
        result.validate()  # Marker is infrastructure data, not a restored grant.
        return result

    def observation_current(self,expected_identity=None):
        if not _registered(self,ConsentNamespace):return False
        try:
            env=self._state['environment']
            if env.observe()[1]!=self._state['sid']:raise ValueError('namespace SID mismatch')
            for path,directory in ((self.path.parent,True),(self.path,True),
                    (self.path/'consumption',True),(self.path/'consumption/authority.json',False),
                    (self.path/'consumption/registry.sqlite3',False)):
                env.security(path,directory=directory)
            if self._state['ready_bytes'] is not None:
                path=self.path/'namespace-ready.json';check_path(path)
                env.security(path,directory=False)
                if (path.stat().st_size>4096 or path.read_bytes()!=self._state['ready_bytes']
                        or {p.name for p in self.path.iterdir()}!={'consumption','namespace-ready.json'}):
                    raise ValueError('namespace readiness lost')
                # check_path(ready) just checked this directory and every
                # ancestor in this SAME observation. No positive result is
                # carried to another gate; read the live object identity here.
                if expected_identity is not None:
                    info=self.path.stat()
                    if (not info.st_dev or not info.st_ino
                            or (info.st_dev,info.st_ino)!=expected_identity):
                        raise ValueError('namespace object changed')
            return not self._state['revoked']
        except Exception:
            self._state['revoked']=True
            return False

    def validate(self,*,require_ready=True):
        with self._lock:
            try:
                if not self.observation_current():raise ValueError('namespace observation UNKNOWN')
                env=self._state['environment']
                for path in (self.path.parent,self.path,self.path/'consumption'):
                    check_path(path);env._state['privacy'].check(path,directory=True)
                self._authority._base()
                if require_ready:
                    path=self.path/'namespace-ready.json';check_path(path)
                    env.security(path,directory=False)
                    expected=canonical(self._ready())
                    if (path.stat().st_size>4096 or path.read_bytes()!=expected
                            or {p.name for p in self.path.iterdir()}!={'consumption','namespace-ready.json'}):
                        raise ValueError('namespace creation return UNKNOWN')
                    self._state['ready_bytes']=expected
                from app.services.personal_local_source import _records
                # Reopen validates the EXISTING schema/rows/artifacts, without
                # repairing, consuming, publishing or reconstructing a grant.
                with self._authority.registry() as connection:
                    for approval_id,_,_ in _records(connection,self._authority):
                        directory=self.path/'consumption'/approval_id
                        env.security(directory,directory=True)
                        env.security(directory/'source-reservation.json',directory=False)
                return self
            except Exception:
                self._state['revoked']=True
                raise


@dataclass(frozen=True,repr=False)
class ConsentSubject:
    approved_commit: str
    sid: str
    approval_id: str
    config_bytes: bytes
    spec_bytes: bytes
    namespace_path: str
    namespace_identity: tuple
    namespace_id: str
    windows_binding: bytes|None=None

    @classmethod
    def capture_fixture(cls,config,spec,namespace,*,approved_commit,approval_id):
        from app.services.personal_local_authority import validate_synthetic,spec_wire
        if not _registered(namespace,ConsentNamespace):raise ValueError('registered namespace required')
        env=namespace._state['environment']
        with namespace._lock:
            namespace.validate()
            validate_synthetic(config,spec,env._state['clock']())
            if env.observe()[0]!=approved_commit or re.fullmatch('[0-9a-f]{40}',approved_commit) is None:
                raise ValueError('reviewed commit mismatch')
            if type(approval_id) is not str or re.fullmatch('[0-9a-f]{32}',approval_id) is None:
                raise ValueError('stable approval identity required')
            _require_windows_disjoint(config,namespace)
            return cls(approved_commit,env.observe()[1],approval_id,config.to_bytes(),canonical(spec_wire(spec)),
                str(namespace.path),tuple(identity(namespace.path)),namespace._state['namespace_id'],env._state['windows_binding'])

    def to_bytes(self):
        value=dict(kind=KIND,commit=self.approved_commit,sid=self.sid,approval_id=self.approval_id,
            config=json.loads(self.config_bytes),spec=json.loads(self.spec_bytes),namespace=self.namespace_path,
            namespace_identity=self.namespace_identity,namespace_id=self.namespace_id)
        if self.windows_binding is not None:value['windows']=json.loads(self.windows_binding)
        return canonical(value)

    @property
    def digest(self):return hashlib.sha256(self.to_bytes()).hexdigest()

    def fields(self):
        return (self.approved_commit,self.sid,self.approval_id,self.config_bytes,self.spec_bytes,
                self.namespace_path,self.namespace_identity,self.namespace_id,self.windows_binding)


class ConsentSession:
    def __init__(self,*args,**kwargs):raise ValueError('registered consent session required')

    @classmethod
    def begin_fixture(cls,subject,namespace):
        if type(subject) is not ConsentSubject or not _registered(namespace,ConsentNamespace):
            raise ValueError('exact subject and namespace required')
        namespace.validate()
        raw=subject.to_bytes()
        if len(raw)>65536:raise ValueError('bounded consent subject required')
        result=object.__new__(cls);result._lock=namespace._lock
        result._state=_TrialState(subject=subject,raw=raw,namespace=namespace,
            challenge=secrets.token_hex(16),used=False)
        return _register(result)

    def confirm_fixture(self):
        if not _registered(self,ConsentSession):raise ValueError('registered session required')
        with self._lock:
            state=self._state
            if state['used']:raise ValueError('challenge already consumed')
            state['used']=True  # Cancel, errors and UNKNOWN do not re-arm it.
            subject=state['subject'];ns=state['namespace'];env=ns._state['environment']
            _validate_subject(subject,state['raw'],ns)
            # Display exactly the immutable reviewed bytes. Fixture only; no
            # console/GUI/native identity is touched and no payload is logged.
            view=subject.to_bytes();challenge=state['challenge']
            if len(env._state['displays'])>=128:raise ValueError('bounded consent history exhausted')
            env._state['displays'].append((subject.digest,challenge))
            callback=env._state['after_display']
            if callback is not None:callback(view,challenge)
            if env._state['interactive'] is not True:raise ValueError('interactive confirmation required')
            decision=env._state['decision']
            if decision=='cancel':return None
            expected=f'APPROVE {subject.approval_id} {subject.digest} {challenge}'
            response=expected if decision=='approve' else str(decision)
            if response!=expected:raise ValueError('consent challenge mismatch')
            _validate_subject(subject,state['raw'],ns)  # After display/input too.
            receipt=object.__new__(ConsentReceipt);receipt._lock=self._lock
            from app.services.personal_local_authority import parse_spec
            spec=parse_spec(json.loads(subject.spec_bytes))
            receipt._state=_TrialState(subject=subject,raw=state['raw'],fields=subject.fields(),digest=subject.digest,
                not_before=spec.not_before,not_after=spec.not_after,namespace=ns,bound=None,revoked=False)
            return _register(receipt)


def _require_windows_disjoint(config,namespace):
    if namespace._state['environment']._state['windows'] is not None and (config.root_path==namespace.path
            or config.root_path.is_relative_to(namespace.path) or namespace.path.is_relative_to(config.root_path)):
        raise ValueError('trial and Windows namespace must be separate')


def _validate_subject(subject,raw,namespace):
    from app.services.personal_local_authority import parse_spec
    from app.services.personal_local_trial import PersonalLocalRealTrialConfig
    env=namespace._state['environment']
    if (any(type(value) is not str or re.fullmatch(pattern,value) is None for value,pattern in (
            (subject.approved_commit,'[0-9a-f]{40}'),(subject.approval_id,'[0-9a-f]{32}'),
            (subject.namespace_id,'[0-9a-f]{32}'),(subject.sid,r'S-1-5-21-\d+-\d+-\d+-\d+')))
            or type(subject.config_bytes) is not bytes or type(subject.spec_bytes) is not bytes):
        raise ValueError('exact consent subject fields required')
    if (subject.to_bytes()!=raw or env.observe()!=(subject.approved_commit,subject.sid)
            or subject.windows_binding!=env._state['windows_binding']
            or str(namespace.path)!=subject.namespace_path or tuple(identity(namespace.path))!=subject.namespace_identity
            or namespace._state['namespace_id']!=subject.namespace_id or not namespace.observation_current()):
        raise ValueError('consent subject changed or UNKNOWN')
    config=PersonalLocalRealTrialConfig.from_bytes(subject.config_bytes)
    parse_spec(json.loads(subject.spec_bytes)).validate_for(config,env._state['clock']())
    _require_windows_disjoint(config,namespace)  # Public subject construction must use the same policy.


class ConsentReceipt:
    def __init__(self,*args,**kwargs):raise ValueError('live fixture consent required')

    def current(self,source=None):
        if not _registered(self,ConsentReceipt):return False
        with self._lock:
            state=self._state
            if state['revoked']:return False
            try:
                subject=state['subject'];ns=state['namespace'];env=ns._state['environment']
                now=env._state['clock']()
                # Immutable DATA snapshot, not a cached positive verdict. Full
                # config parsing/display checks happen before confirmation and
                # source binding; physical registry checks stay in the source.
                if (subject.fields()!=state['fields'] or env.observe()!=(subject.approved_commit,subject.sid)
                        or str(ns.path)!=subject.namespace_path or ns._state['namespace_id']!=subject.namespace_id
                        or not ns.observation_current(subject.namespace_identity)
                        or type(now) not in (int,float) or not math.isfinite(now)
                        or not state['not_before']<=now<state['not_after']):
                    raise ValueError('consent currentness UNKNOWN')
                bound=None if state['bound'] is None else state['bound']()
                if state['bound'] is not None and bound is None:raise ValueError('source binding lost')
                if source is not None and bound is not source:return False
                if bound is not None and bound._state['reserved']:self.check_reservation_security()
                return True
            except Exception:
                state['revoked']=True
                return False

    def check_reservation_security(self,*,creating=False):
        if not _registered(self,ConsentReceipt):raise ValueError('registered fixture consent required')
        with self._lock:
            try:
                if self._state['revoked']:raise ValueError('consent revoked')
                ns=self._state['namespace'];env=ns._state['environment']
                directory=ns.path/'consumption'/self._state['subject'].approval_id
                # Future path facts are checked before creation too. Real
                # native ACL observations remain behind the CLOSED provider.
                env.security(directory,directory=True,allow_missing=creating)
                env.security(directory/'source-reservation.json',directory=False,allow_missing=creating)
            except Exception:
                self._state['revoked']=True
                raise

    def bind_source(self,source,config,spec,approval_id):
        from app.services.personal_local_authority import spec_wire
        with self._lock:
            subject=self._state['subject']
            if (not self.current() or self._state['bound'] is not None or subject.approval_id!=approval_id
                    or subject.config_bytes!=config.to_bytes() or subject.spec_bytes!=canonical(spec_wire(spec))):
                self._state['revoked']=True
                raise ValueError('consent does not authorize this source')
            self._state['bound']=weakref.ref(source)

    def revoke(self):
        if _registered(self,ConsentReceipt):
            with self._lock:self._state['revoked']=True

    def issue_approval_fake(self,config,spec,*,network=None):
        from app.services.personal_local_source import SyntheticApprovalSource
        from app.services.personal_local_authority import TrialExecutionApproval
        if not _registered(self,ConsentReceipt):raise ValueError('registered fixture consent required')
        with self._lock:
            source=SyntheticApprovalSource.approve(config,spec,approval_id=self._state['subject'].approval_id,consent=self)
            return TrialExecutionApproval.synthetic(config,spec,source=source,clock=self._state['namespace']._state['environment']._state['clock'],network=network)

    def issue_fake(self,config,spec,*,network=None):
        from app.services.personal_local_trial import PersonalLocalRealTrialLaunch
        return PersonalLocalRealTrialLaunch.from_approval(self.issue_approval_fake(config,spec,network=network))
