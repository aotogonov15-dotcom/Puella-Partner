"""Registered first-trial issuance and authenticated bootstrap, not a new host.

Real source authority is CLOSED. The public synthetic source authenticates ONLY
fixture/Fake messages; it is not a secret or a real execution credential.
"""
import hashlib
import hmac
import json
import math
import os
import secrets
import re
import threading
import time
import weakref
from dataclasses import asdict
from pathlib import Path

from app.services.personal_local_trial import canonical, PersonalLocalRealTrialConfig, _TrialState, _ISSUED, _ISSUED_LOCK, ENVELOPE
from app.services.personal_local_connection import ConnectionRuntime, TrialApprovalSpec, LIMITS

SYNTHETIC = 'synthetic-reviewed-v1'
REAL = 'personal-reviewed-v1'
_SYNTHETIC_KEY = hashlib.sha256(b'puella-fixture-only-issuer-v1-NOT-A-REAL-CREDENTIAL').digest()
_SPENT = set()
_SPENT_LOCK = threading.RLock()
MAX_BOOT = 65536


def source_key(realm):
    if realm == SYNTHETIC:return _SYNTHETIC_KEY
    # No flag, environment/JSON key, restore path or real authority factory.
    # An approved real source must be provided by separately reviewed C consent.
    raise ValueError('real execution authorization is CLOSED')


def _registered(value):
    with _ISSUED_LOCK:
        ref = _ISSUED.get(value)
        return ref is not None and ref() is value._state


def spec_wire(spec):
    return asdict(spec)


def parse_spec(value):
    value = dict(value)
    value['runtime'] = ConnectionRuntime(**value['runtime'])
    value['limits'] = tuple(tuple(p) for p in value['limits'])
    return TrialApprovalSpec(**value)


def sign(key, purpose, body):
    return dict(body=body, mac=hmac.new(key,purpose.encode()+b'\0'+canonical(body),hashlib.sha256).hexdigest())


def verify(key,purpose,packet):
    if type(packet) is not dict or set(packet) != {'body','mac'} or type(packet['mac']) is not str:
        raise ValueError('bootstrap authentication refused')
    expected = sign(key,purpose,packet['body'])['mac']
    if not hmac.compare_digest(expected,packet['mac']):raise ValueError('bootstrap authentication refused')
    return packet['body']


def validate_synthetic(config, spec, now=None):
    if type(config) is not PersonalLocalRealTrialConfig or type(spec) is not TrialApprovalSpec:
        raise ValueError('exact trial approval required')
    if config.mode != 'synthetic' or spec.runtime.scope != 'synthetic':
        raise ValueError('synthetic issuer cannot approve real execution')
    from app.services.personal_local_tts import _runtime_id
    spec.validate_for(config,time.monotonic() if now is None else now)
    if config.runtime_id != _runtime_id() or spec.runtime.fixture != config.root:
        raise ValueError('fixed fixture target required')
    spec.runtime.validate()


class TrialExecutionApproval:
    def __init__(self,*args,**kwargs):raise ValueError('registered issuer required')

    @classmethod
    def synthetic(cls,config,spec,*,source=None,clock=time.monotonic,network=None):
        validate_synthetic(config,spec,clock())
        return cls._issue(config,spec,SYNTHETIC,clock,source,network)

    @classmethod
    def _issue(cls,config,spec,realm,clock,source=None,network=None):
        key=source_key(realm)  # Real source is CLOSED, before any object or file.
        if realm==SYNTHETIC:
            validate_synthetic(config,spec,clock())
            from app.services.personal_local_source import SyntheticApprovalSource
            if type(source) is not SyntheticApprovalSource or not source.valid_for(config,spec):
                raise ValueError('registered synthetic source required')
        now=clock();spec.validate_for(config,now)
        with _SPENT_LOCK:
            claim=(realm,config.trial_id)
            if claim in _SPENT or len(_SPENT)>=256:raise ValueError('trial issuance already consumed')
            _SPENT.add(claim)  # Never refund UNKNOWN, failed publication, GC or a different root.
        source.reserve(config,spec)  # Durable external consumption BEFORE any approval/Launch.
        spec.validate_for(config,clock())
        if not source.current():raise ValueError('source reservation UNKNOWN')
        token=object.__new__(cls)
        token._lock=source._lock;token._clock=clock;token._parsed_config=config
        token._state=_TrialState(config=config.to_bytes(),spec=spec,realm=realm,key=key,revoked=False,
            issued=now,expires=spec.not_after,bound=None,nonce=secrets.token_hex(32),role='parent',source=source,network=network)
        if network is not None:
            from app.services.personal_local_network import TrialNetworkCondition
            if type(network) is not TrialNetworkCondition:raise ValueError('exact trial network condition required')
            network.bind(token,config,spec)  # Reservation is never refunded if observation fails.
        body=dict(purpose='issued-personal-local',realm=realm,config=json.loads(config.to_bytes()),
            spec=spec_wire(spec),nonce=token._state['nonce'],expires=spec.not_after)
        if 'consent_sha256' in source._state['binding']:body['consent_sha256']=source._state['binding']['consent_sha256']
        if network is not None:body['network_sha256']=network._state['digest']
        envelope=canonical(body)
        from app.smoke.tts_first_trial_coordinator import exclusive_stream
        with exclusive_stream(config.root_path/ENVELOPE) as file:
            file.write(envelope);file.flush();os.fsync(file.fileno())
        token._state['envelope']=envelope
        with _ISSUED_LOCK:_ISSUED[token]=weakref.ref(token._state)
        return token

    def current(self,launch=None):
        registered=False
        try:
            if type(self) is not TrialExecutionApproval or not _registered(self):return False
            registered=True
            with self._lock:
                state=self._state
                if not hmac.compare_digest(source_key(state['realm']),state['key']):state['revoked']=True
                if state['role']=='parent' and not state['source'].current():state['revoked']=True
                if state['role']=='parent' and state.get('network') is not None and not state['network'].current(self):
                    state['revoked']=True
                if state['realm']==SYNTHETIC:
                    from app.services.personal_local_tts import _runtime_id
                    if self.config.runtime_id!=_runtime_id():state['revoked']=True
                bound=state['bound']
                if launch is not None and (bound is None or bound() is not launch):return False
                now=self._clock()
                if (type(now) not in (int,float) or not math.isfinite(now)
                        or not state['issued'] <= now < state['expires']):state['revoked']=True
                return not state['revoked']
        except Exception:
            if registered:
                with self._lock:self._state['revoked']=True
            return False

    def consume_for(self,launch):
        with self._lock:
            if not self.current() or self._state['bound'] is not None:raise ValueError('launch approval already consumed')
            self._state['bound']=weakref.ref(launch)

    def revoke(self):
        if type(self) is not TrialExecutionApproval or not _registered(self):return
        with self._lock:self._state['revoked']=True

    @property
    def config(self):return self._parsed_config

    def matches(self,config,spec):
        return (self.current() and type(config) is PersonalLocalRealTrialConfig and type(spec) is TrialApprovalSpec
                and config.to_bytes()==self._state['config'] and spec==self._state['spec'])

    def admitted(self):
        return (self.current() and self._state['role']=='child' and self._state['pid']==os.getpid())

    def lease_current(self):
        with self._lock:
            scope=self._state.get('lease_scope')
            return self.admitted() and self._state.get('lease') is True and scope is not None and not scope.closed

    def verification_scope(self,cancelled):
        from app.services.personal_local_trial import _CreatorLease
        return _CreatorLease(self,cancelled)


def require_real(authorization):
    source_key(REAL)  # Default CLOSED before touching caller-supplied values.
    if (type(authorization) is not TrialExecutionApproval or not authorization.current()
            or authorization._state['realm'] != REAL):raise ValueError('registered real approval required')
    return authorization


def child_approval(config,spec,body,pid,clock):
    """Only called after source authentication and durable child consumption."""
    realm=body['realm'];key=source_key(realm)
    token=object.__new__(TrialExecutionApproval)
    token._lock=threading.RLock();token._clock=clock;token._parsed_config=config
    token._state=_TrialState(config=config.to_bytes(),config_bytes=config.to_bytes(),spec=spec,realm=realm,key=key,
        revoked=False,issued=spec.not_before,expires=spec.not_after,bound=None,nonce=body['nonce'],
        role='child',pid=pid,session_id=body['session_id'],lease=False)
    from app.services.personal_local_trial import TrialAsset
    token._envelope=TrialAsset('plan',str(config.root_path/ENVELOPE),body['envelope_size'],body['envelope_sha256'])
    with _ISSUED_LOCK:_ISSUED[token]=weakref.ref(token._state)
    return token


def effective_recipe(config,spec):
    # Same selection for issuance, TtsService, native create and child binding.
    if spec.runtime.scope == 'synthetic':
        from app.services.personal_local_tts import _target
        python,args,cwd,env=_target()
        return (Path(python),tuple(args),Path(cwd),dict(env))
    recipe=spec.runtime.resolve(config)
    return (Path(recipe['command'][0]),tuple(recipe['command'][1:]),Path(recipe['cwd']),recipe['environment'])


def current_process_identity():
    """No process launch, model import or new HANDLE ownership."""
    import ctypes
    from ctypes import wintypes as w
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.GetCurrentProcess.argtypes,k.GetCurrentProcess.restype=[],w.HANDLE
    k.GetProcessTimes.argtypes,k.GetProcessTimes.restype=[w.HANDLE,*([ctypes.POINTER(w.FILETIME)]*4)],w.BOOL
    times=[w.FILETIME() for _ in range(4)]
    if not k.GetProcessTimes(k.GetCurrentProcess(),*(ctypes.byref(t) for t in times)):
        raise ValueError('bootstrap identity unavailable')
    return os.getpid(),(times[0].dwHighDateTime<<32)|times[0].dwLowDateTime


def read_packet(stream):
    raw=stream.readline(MAX_BOOT+1)
    if not raw or len(raw.encode('utf-8'))>MAX_BOOT or not raw.endswith('\n'):
        raise ValueError('bounded bootstrap required')
    return json.loads(raw)


def write_packet(stream,packet):
    raw=canonical(packet).decode()+'\n'
    if len(raw.encode())>MAX_BOOT:raise ValueError('bounded bootstrap required')
    stream.write(raw);stream.flush()


def child_accept(offer,stdin,stdout,*,synthetic=False,identity=current_process_identity,clock=time.monotonic,validate_target=None):
    """Compiled caller selects the trust domain, never a packet/env/argv flag."""
    realm=SYNTHETIC if synthetic else REAL
    key=source_key(realm)
    if type(offer) is not dict or set(offer)!={'type','offer'}:raise ValueError('bootstrap offer refused')
    body=verify(key,'offer',offer['offer'])
    if offer.get('type')!='personal_local_offer' or body['realm']!=realm:raise ValueError('entry domain refused')
    if (set(body)!={'realm','config','spec','nonce','generation','session_id','parent_pid','root_pid','envelope_size','envelope_sha256'}
            or any(type(body[k]) is not int or body[k]<=0 for k in ('parent_pid','root_pid','envelope_size'))
            or any(type(body[k]) is not str or re.fullmatch('[0-9a-f]{64}',body[k]) is None for k in ('nonce','envelope_sha256'))
            or type(body['generation']) is not str or re.fullmatch('[0-9a-f]{32}',body['generation']) is None
            or type(body['session_id']) is not str or not 0<len(body['session_id'])<=64):
        raise ValueError('bootstrap context refused')
    config=PersonalLocalRealTrialConfig.from_bytes(canonical(body['config']))
    spec=parse_spec(body['spec']);spec.validate_for(config,clock())
    if (synthetic and (config.mode!='synthetic' or spec.runtime.scope!='synthetic')
            or not synthetic and (config.mode!='real-disabled' or spec.runtime.scope!='reviewed')):
        raise ValueError('entry target refused')
    if synthetic:
        spec.runtime.validate()
        if spec.runtime.fixture!=config.root:raise ValueError('entry fixture refused')
    else:
        recipe=spec.runtime.resolve(config)
        import sys
        if (not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode
                or str(Path(sys.executable))!=recipe['command'][0] or str(Path.cwd())!=recipe['cwd']
                or sys.version_info[:3]!=(3,10,20)):
            raise ValueError('entry runtime refused')
        expected={k.upper():v for k,v in recipe['environment'].items()}
        if {k.upper():v for k,v in os.environ.items()}!=expected:raise ValueError('entry environment refused')
    if validate_target is not None:validate_target(config,spec)
    pid,created=identity();challenge=secrets.token_hex(32)
    hello=dict(type='personal_local_hello',pid=pid,created=created,challenge=challenge)
    write_packet(stdout,hello)
    packet=read_packet(stdin)
    if set(packet)!={'type','commit'} or packet['type']!='personal_local_commit':raise ValueError('bootstrap commit refused')
    commit=verify(key,'commit',packet['commit'])
    expected=dict(offer_sha256=hashlib.sha256(canonical(body)).hexdigest(),pid=pid,created=created,challenge=challenge)
    if commit != expected:raise ValueError('bootstrap correlation refused')
    spec.validate_for(config,clock())
    # Durable one-shot child entry receipt. No replay/refund after UNKNOWN.
    from app.smoke.tts_first_trial_coordinator import exclusive_stream
    with exclusive_stream(config.root_path/'.personal-local-entry-consumed') as file:
        file.write(canonical(dict(trial_id=config.trial_id,nonce=body['nonce'],generation=body['generation'])))
        file.flush();os.fsync(file.fileno())
    spec.validate_for(config,clock())
    ack=sign(key,'ack',expected)
    write_packet(stdout,dict(type='personal_local_ack',ack=ack))
    return child_approval(config,spec,body,pid,clock),body
