"""First-trial contract. Only guarded synthetic capabilities can be issued.

Real configurations are data, never authority. There is deliberately no real
issuer in approval A. Runtime trust does not authorize model/reference assets.
"""
from contextlib import contextmanager
from dataclasses import dataclass, asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time
import weakref

from app.services.irodori_worker_settings import normalize_settings

TEXT = 'こんにちは、音声の接続を確認します。'
ENVELOPE = '.personal-local-first-trial.json'
ROLES = frozenset({'base', 'codec', 'tokenizer', 'sony', 'reference', 'notice'})
_ISSUED = weakref.WeakKeyDictionary()
_ISSUED_LOCK = threading.RLock()


class _TrialState(dict):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()


@dataclass(frozen=True)
class TrialAsset:
    role: str
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class TrialRuntimeTarget:
    """Future B-supplied identities, no discovery/read/import methods."""
    interpreter: str
    upstream: str
    site_packages: str
    system_root: str

    def recipe(self, root):
        from app.smoke.tts_source_pin import lexical_path
        if any(type(p) is not str or '\x00' in p for p in (self.interpreter, self.upstream, self.site_packages, self.system_root)):
            raise ValueError('literal runtime target paths required')
        interpreter, upstream, packages = (lexical_path(p) for p in (self.interpreter, self.upstream, self.site_packages))
        if interpreter.name.lower() != 'python.exe':raise ValueError('fixed Python interpreter required')
        system = lexical_path(self.system_root, min_parts=2)
        repo = Path(__file__).resolve().parents[2]
        environment = dict(SystemRoot=str(system), WINDIR=str(system), PATH=str(system/'System32'),
            HOME=str(root/'home'), USERPROFILE=str(root/'home'), LOCALAPPDATA=str(root/'local'),
            APPDATA=str(root/'roaming'), TEMP=str(root/'tmp'), TMP=str(root/'tmp'),
            HF_HOME=str(root/'cache/hf'), TORCH_HOME=str(root/'cache/torch'), NUMBA_CACHE_DIR=str(root/'cache/numba'),
            HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', CUDA_VISIBLE_DEVICES='0')
        return (str(interpreter), ['-I','-S','-B',str(repo/'app/smoke/worker_bootstrap.py'),
            '--personal-local-first-trial', str(root), str(root/ENVELOPE)], str(root/'worker'), environment,
            str(upstream), str(packages))


@dataclass(frozen=True)
class PersonalLocalRealTrialConfig:
    root: str
    trial_id: str
    runtime_id: str
    assets: tuple[TrialAsset, ...]
    rights: tuple[tuple[str, str], ...]
    settings_json: str = '{}'
    text: str = TEXT
    mode: str = 'real-disabled'
    worker_lifetime: int = 1200
    session_ready: int = 900
    operation_timeout_ms: int = 180000
    fault: str = 'none'  # Synthetic fault injection only; no real admission.
    runtime: TrialRuntimeTarget | None = None
    layout: str = 'legacy-v1'

    @property
    def root_path(self):
        return Path(self.root)

    @property
    def settings(self):
        return json.loads(self.settings_json)

    @property
    def reference(self):
        return Path(next(a.path for a in self.assets if a.role == 'reference'))

    def validate(self):
        from app.smoke.tts_source_pin import lexical_path
        root = lexical_path(self.root)
        if (self.mode not in {'synthetic', 'real-disabled'} or re.fullmatch(r'[a-z0-9-]{1,64}', self.trial_id) is None
                or re.fullmatch(r'[0-9a-f]{64}', self.runtime_id) is None or self.text != TEXT
                or self.fault not in {'none', 'stale', 'revision', 'runtime', 'timeout', 'watermark',
                                      'wav_corrupt', 'wav_partial', 'wav_empty'}
                or self.layout not in {'legacy-v1', 'hf-v1'}):
            raise ValueError('first trial configuration refused')
        if self.mode == 'synthetic' and self.runtime is not None:
            raise ValueError('synthetic issuer cannot select real runtime')
        if self.mode == 'real-disabled':
            if type(self.runtime) is not TrialRuntimeTarget or self.fault != 'none':
                raise ValueError('explicit real target data required')
            if hashlib.sha256(canonical(self.runtime.recipe(root))).hexdigest() != self.runtime_id:
                raise ValueError('real target recipe identity mismatch')
        if not self.assets or len(self.assets) > 64 or {a.role for a in self.assets} != ROLES:
            raise ValueError('explicit trial asset set required')
        if len({a.path for a in self.assets}) != len(self.assets) or sum(a.role == 'reference' for a in self.assets) != 1:
            raise ValueError('trial asset identity refused')
        for asset in self.assets:
            path = lexical_path(asset.path)
            if (not path.is_relative_to(root) or path == root or path.is_relative_to(root/'wav')
                    or path.is_relative_to(root/'tmp')
                    or self.layout == 'legacy-v1' and path.is_relative_to(root/'cache')
                    or type(asset.size) is not int or not 0 < asset.size <= 8*1024**3
                    or re.fullmatch(r'[0-9a-f]{64}', asset.sha256) is None):
                raise ValueError('trial asset refused')
        notices = {a.sha256 for a in self.assets if a.role == 'notice'}
        if (len(self.rights) != 5 or {k for k, _ in self.rights} != ROLES-{'notice'}
                or any(v not in notices for _, v in self.rights)):
            raise ValueError('trial rights record mismatch')
        if self.layout == 'hf-v1':
            from app.services.personal_local_connection import validate_layout
            validate_layout(self)
        settings = normalize_settings(self.settings)
        if settings.get('num_candidates', 1) != 1 or canonical(self.settings).decode() != self.settings_json:
            raise ValueError('fixed single-candidate settings required')
        for value, limit in ((self.worker_lifetime, 86400), (self.session_ready, 1200),
                             (self.operation_timeout_ms, 600000)):
            if type(value) is not int or not 0 < value <= limit:
                raise ValueError('bounded trial time required')
        return self

    def to_bytes(self):
        value = asdict(self)
        if self.layout == 'legacy-v1':value.pop('layout')  # Preserve old v1 canonical bytes.
        return canonical(dict(version=1, purpose='personal-local-first-trial', **value))

    @classmethod
    def from_bytes(cls, raw):
        if type(raw) is not bytes or len(raw) > 32768:
            raise ValueError('bounded trial bytes required')
        value = json.loads(raw)
        if value.pop('version', None) != 1 or value.pop('purpose', None) != 'personal-local-first-trial':
            raise ValueError('trial purpose refused')
        value['assets'] = tuple(TrialAsset(**a) for a in value['assets'])
        value['rights'] = tuple(tuple(p) for p in value['rights'])
        if value.get('runtime') is not None:value['runtime'] = TrialRuntimeTarget(**value['runtime'])
        result = cls(**value).validate()
        if result.to_bytes() != raw:
            raise ValueError('canonical trial bytes required')
        return result


class PersonalLocalRealTrialLaunch:
    """Exact, registered capability. Copy/JSON/fake issuers cannot mint real permission."""
    def __init__(self, *args, **kwargs):
        raise ValueError('explicit synthetic issuance required; real execution is NO-GO')

    @classmethod
    def issue_real(cls, *args, **kwargs):
        from app.services.personal_local_connection import validate_real_issuance
        return cls.from_approval(validate_real_issuance(*args, **kwargs))

    @classmethod
    def from_approval(cls,approval):
        from app.services.personal_local_authority import TrialExecutionApproval
        if type(approval) is not TrialExecutionApproval or not approval.current() or approval._state['role']!='parent':
            raise ValueError('registered parent approval required')
        state=approval._state
        config=PersonalLocalRealTrialConfig.from_bytes(state['config'])
        state['spec'].validate_for(config,approval._clock())
        result=cls._allocate(config,approval._clock,state['issued'],state['expires'])
        # Source revocation and Native effect_scope share one linearization
        # point. No completed revoke may leave an older yielded True usable.
        result._lock=approval._lock
        approval.consume_for(result)  # Before registration; a lost result never refunds it.
        result._state['approval']=approval
        envelope=state['envelope']
        result._envelope=TrialAsset('plan',str(config.root_path/ENVELOPE),len(envelope),hashlib.sha256(envelope).hexdigest())
        try:
            with _ISSUED_LOCK:_ISSUED[result]=weakref.ref(result._state)
        except BaseException:
            approval.revoke();raise
        return result

    @classmethod
    def _allocate(cls,config,clock,issued,expires):
        result=object.__new__(cls)
        result._bytes,result._clock=config.to_bytes(),clock
        result._parsed_config=PersonalLocalRealTrialConfig.from_bytes(result._bytes)
        result._lock=threading.RLock()
        result._state=_TrialState(config_bytes=result._bytes,issued=issued,expires=expires,revoked=False,
            requests={},completed=set(),session_reserved=False,session_id=None,worker=False,lease=False,binding=None,sent=set())
        return result

    @classmethod
    def issue_synthetic(cls, config, *, valid_for=3600, clock=time.monotonic):
        from app.services.personal_local_tts import _runtime_id
        from app.smoke.paths import normalized_absolute, check_path
        if type(config) is not PersonalLocalRealTrialConfig or config.validate().mode != 'synthetic':
            raise ValueError('synthetic configuration required')
        fixture = normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
        root = normalized_absolute(config.root)
        if root == fixture or not root.is_relative_to(fixture) or config.runtime_id != _runtime_id():
            raise ValueError('guarded synthetic target required')
        check_path(root)
        if type(valid_for) not in (int, float) or not math.isfinite(valid_for) or not 0 < valid_for <= 86400:
            raise ValueError('bounded trial grant required')
        now = clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ValueError('finite trial clock required')
        result = cls._allocate(config,clock,now,now+valid_for)
        envelope = canonical(dict(purpose='synthetic-only', config=json.loads(result._bytes), expires=now+valid_for))
        # Exclusive issuance receipt is never restored/reissued, even after partial
        # write/UNKNOWN. It is synthetic evidence, not a real grant on disk.
        from app.smoke.tts_first_trial_coordinator import exclusive_stream
        with exclusive_stream(root/ENVELOPE) as file:
            file.write(envelope)
            file.flush()
            os.fsync(file.fileno())
        result._envelope = TrialAsset('plan', str(root/ENVELOPE), len(envelope), hashlib.sha256(envelope).hexdigest())
        with _ISSUED_LOCK:
            _ISSUED[result] = weakref.ref(result._state)
        return result

    @property
    def config(self):
        # Memoize immutable canonical DATA only. Every admission still checks
        # exact registered bytes, target, current clock/revocation/live lease.
        # No positive authority, physical identity or file hash is cached here.
        if self._bytes == self._state['config_bytes']:return self._parsed_config
        return PersonalLocalRealTrialConfig.from_bytes(self._bytes)

    @property
    def plan_bytes(self):
        return self._bytes

    def admitted(self):
        registered_state = None
        try:
            with _ISSUED_LOCK:
                registered = _ISSUED.get(self)
                if registered is None or registered() is not self._state:
                    return False
                registered_state = self._state
            with self._lock:
                if self._bytes != self._state['config_bytes']:
                    self._state['revoked'] = True
                    return False
                from app.services.personal_local_tts import _runtime_id
                from app.smoke.paths import normalized_absolute
                config = self.config
                approval=self._state.get('approval')
                if approval is not None:
                    target_ok=approval.current(self) and approval._state['config']==self._bytes
                else:
                    root = normalized_absolute(config.root)
                    fixture = normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
                    target_ok = (config.mode == 'synthetic' and config.runtime_id == _runtime_id()
                                 and root != fixture and root.is_relative_to(fixture))
                now = self._clock()  # Target/config validation cannot extend the deadline.
                if not target_ok or type(now) not in (int, float) or not math.isfinite(now) or not self._state['issued'] <= now < self._state['expires']:
                    self._state['revoked'] = True
                return (target_ok and not self._state['revoked'] and type(now) in (int, float)
                        and math.isfinite(now) and self._state['issued'] <= now < self._state['expires'])
        except Exception:
            # UNKNOWN is terminal for this exact registered capability. An
            # unregistered copy must not revoke the original's shared state.
            if registered_state is not None:
                with self._lock:registered_state['revoked'] = True
            return False

    def revoke(self):
        with self._lock:
            self._state['revoked'] = True

    @contextmanager
    def effect_scope(self):
        with self._lock:
            yield self.lease_current()

    def lease_current(self):
        """Cross-thread witness only; physical recheck/release stays creator-owned."""
        with self._lock:
            scope = self._state.get('lease_scope')
            return (self.admitted() and self._state['lease'] and type(scope) is _CreatorLease
                    and scope.launch is self and not scope.closed)

    def matches(self, command, cwd, environment):
        if not self.admitted():return False
        python,args,expected_cwd,env=self.connection_recipe()
        return tuple(command) == (str(python), *args) and Path(cwd) == Path(expected_cwd) and environment == env and self.admitted()

    def connection_recipe(self):
        approval=self._state.get('approval')
        if approval is not None:
            from app.services.personal_local_authority import effective_recipe
            return effective_recipe(self.config,approval._state['spec'])
        from app.services.personal_local_tts import _target
        return _target()

    @property
    def requires_handoff(self):return self._state.get('approval') is not None

    def bind_native(self,process,owner):
        with self._lock:
            if not self.requires_handoff:return True
            if (not self.admitted() or self._state['worker'] is not process or process.resources is not owner
                    or not self._state.get('native_started') or self._state.get('native_owner') is not None):return False
            self._state['native_owner']=owner
            self._state['native_generation']=owner.generation
            self._state['handoff_buffer']=b''
            return True

    def native_current(self,owner,*,require_lease=False,lease_first=False):
        with self._lock:
            if not self.requires_handoff:return self.admitted()
            process=self._state['worker']
            admitted=self.admitted()
            # Only pure witness fields below this single admission, under the
            # same source/Launch lock. No cached verdict across gates/effects.
            scope=self._state.get('lease_scope')
            lease=(self._state['lease'] and type(scope) is _CreatorLease
                   and scope.launch is self and not scope.closed)
            # Preserve verification_current's original short-circuit order:
            # an absent lease alone must not revoke a valid native binding.
            if lease_first and admitted and not lease:return False
            current=(owner is not None and admitted and self._state.get('native_owner') is owner
                    and self._state.get('native_generation')==owner.generation
                    and process.resources is owner and self._state['session_id'] is not None)
            if not current:self._state['revoked']=True
            return current and (not require_lease or lease)

    def handoff_offer(self,owner):
        from app.services.personal_local_authority import sign,spec_wire
        with self._lock:
            if not self.native_current(owner) or not self.lease_current() or self._state.get('offer') is not None:
                raise ValueError('bootstrap offer refused')
            approval=self._state['approval'];state=approval._state
            body=dict(realm=state['realm'],config=json.loads(self._bytes),spec=spec_wire(state['spec']),
                nonce=state['nonce'],generation=owner.generation,session_id=self._state['session_id'],
                parent_pid=os.getpid(),root_pid=owner.process.pid,
                envelope_size=self._envelope.size,envelope_sha256=self._envelope.sha256)
            self._state['offer']=body
            return canonical(dict(type='personal_local_offer',offer=sign(state['key'],'offer',body)))+b'\n'

    def handoff_receive(self,owner,data):
        """Native creator only: correlate a live Job member, then consume once."""
        from app.services.personal_local_authority import sign,verify,MAX_BOOT
        with self._lock:
            if not self.native_current(owner) or not self.lease_current():raise ValueError('bootstrap no longer current')
            buffered=self._state['handoff_buffer']+data
            if len(buffered)>MAX_BOOT:raise ValueError('bootstrap output bounded')
            if b'\n' not in buffered:
                self._state['handoff_buffer']=buffered;return None
            raw,tail=buffered.split(b'\n',1)
            if tail:raise ValueError('unexpected bootstrap output')
            self._state['handoff_buffer']=b''
            frame=json.loads(raw)
            key=self._state['approval']._state['key']
            commit=self._state.get('commit')
            if commit is None:
                if set(frame)!={'type','pid','created','challenge'} or frame['type']!='personal_local_hello':
                    raise ValueError('bootstrap hello refused')
                pid,created=frame['pid'],frame['created']
                if type(pid) is not int or type(created) is not int or type(frame['challenge']) is not str or re.fullmatch('[0-9a-f]{64}',frame['challenge']) is None:
                    raise ValueError('bootstrap identity refused')
                record=owner.job.records.get(pid)
                if (record is None or not record.identity_known or record.exit_seen
                        or ((record.created.dwHighDateTime<<32)|record.created.dwLowDateTime)!=created):
                    raise ValueError('bootstrap Job member mismatch')
                commit=dict(offer_sha256=hashlib.sha256(canonical(self._state['offer'])).hexdigest(),
                    pid=pid,created=created,challenge=frame['challenge'])
                self._state['commit']=commit  # No retry/refund even if the write result is lost.
                return canonical(dict(type='personal_local_commit',commit=sign(key,'commit',commit)))+b'\n'
            if (set(frame)!={'type','ack'} or frame['type']!='personal_local_ack'
                    or verify(key,'ack',frame['ack'])!=commit or self._state.get('handoff_ready')):
                raise ValueError('bootstrap acknowledgement refused')
            self._state['handoff_ready']=True
            return b''

    def handoff_ready(self,owner):
        return self.native_current(owner) and self._state.get('handoff_ready') is True

    def admits_reference(self, reference, *, no_ref=False):
        try:
            from app.smoke.paths import normalized_absolute
            return self.admitted() and not no_ref and reference is not None and normalized_absolute(reference) == self.config.reference
        except (TypeError, ValueError, OSError):return False

    def reserve_session(self, activation):
        with self._lock:
            if not self.admitted() or self._state['session_reserved']:return False
            self._state['session_reserved'] = True  # Before Session construction; never refund.
            voice = activation.voice_profile
            return (voice is not None and activation.character_lora is None
                    and Path(voice.neutral.reference_audio) == self.config.reference
                    and normalize_settings(voice.neutral.effective_settings()) == normalize_settings(self.config.settings))

    def bind_session(self, session_id):
        with self._lock:
            if not self._state['session_reserved'] or self._state['session_id'] is not None:
                raise ValueError('trial Session already consumed')
            self._state['session_id'] = session_id

    def begin_worker(self, process):
        with self._lock:
            if not self.admitted() or self._state['worker'] is not False:return False
            self._state['worker'] = process
            return True

    def claim_native_start(self, process):
        with self._lock:
            if not self.admitted() or self._state['worker'] is not process or self._state.get('native_started'):
                return False
            self._state['native_started'] = True
            return True

    def request(self, request, *, consume=False):
        try:
            return self._request(request, consume=consume)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    def _request(self, request, *, consume=False):
        with self._lock:
            if not self.admitted():return False
            kind = request.kind
            if kind not in ('preload', 'claim_character', 'prepare_voice', 'generate'):return False
            previous = self._state['requests'].get(kind)
            if previous is not None and previous is not request:return False
            if consume and previous is None:self._state['requests'][kind] = request
            order = ('preload', 'claim_character', 'prepare_voice', 'generate')
            if any(k not in self._state['completed'] for k in order[:order.index(kind)]):return False
            config = self.config
            if kind != 'preload' and request.character_session_id != self._state['session_id']:return False
            if kind == 'preload':
                return request.character_session_mode == 'explicit' and request.lifecycle_owner_id == self._state['session_id']
            if kind == 'claim_character':return request.character_voice.protocol_payload() == {'kind': 'base'}
            reference = request.reference if kind == 'prepare_voice' else request.reference_snapshot
            if reference is None or reference.reference_audio != config.reference:return False
            from app.services.tts_service import VoiceReferenceSnapshot
            if reference != VoiceReferenceSnapshot.create(config.reference, config.settings):return False
            if kind == 'generate':
                return (not request.no_ref and request.text == config.text
                        and normalize_settings(request.settings) == normalize_settings(config.settings)
                        and self._state['binding'] is not None)
            return True

    def accept_response(self, request, response):
        try:return self._accept_response(request, response)
        except (TypeError, ValueError, KeyError, AttributeError):return False

    def _accept_response(self, request, response):
        with self._lock:
            if self.requires_handoff and not self.handoff_ready(self._state.get('native_owner')):return False
            if not self.lease_current() or not self.request(request) or response.get('ok') is not True:return False
            kind = request.kind
            if kind == 'preload' and (response.get('protocol_version') != 4
                    or not {'character_sessions', 'prepared_voice_handles', 'no_ref'} <= set(response.get('capabilities', []))
                    or response.get('character_session_mode') != 'explicit' or response.get('character_state') != 'unclaimed'):
                return False
            if kind == 'preload':self._state['runtime_generation'] = response.get('runtime_generation')
            elif response.get('runtime_generation') != self._state['runtime_generation']:return False
            if kind == 'prepare_voice':
                if any(type(response.get(k)) is not str or not response[k] for k in ('prepared_voice_id', 'reference_revision', 'runtime_generation')):
                    return False
                self._state['binding'] = tuple(response.get(k) for k in ('prepared_voice_id', 'reference_revision', 'runtime_generation'))
            if kind == 'generate' and tuple(response.get(k) for k in ('prepared_voice_id', 'reference_revision', 'runtime_generation')) != self._state['binding']:
                return False
            self._state['completed'].add(kind)
            return True

    def accept_frame(self, raw):
        """Consume before buffer acceptance; partial writes never refund a frame."""
        try:
            with self._lock:
                if not self.lease_current():return False
                payload = json.loads(raw)
                kind = payload['type']
                if kind in self._state['sent']:return False
                if kind == 'shutdown':
                    valid = set(payload) == {'id','type'} and isinstance(payload['id'], str)
                else:
                    request = self._state['requests'].get(kind)
                    valid = request is not None and self.request(request) and payload['id'] == request.request_id
                    if valid and kind == 'preload':
                        valid = (set(payload) == {'id','type','output_dir','character_session_mode'}
                                 and payload['output_dir'] == str(self.config.root_path/'wav')
                                 and payload['character_session_mode'] == 'explicit')
                    if valid and kind != 'preload':
                        valid = payload.get('character_session_id') == self._state['session_id'] and payload.get('runtime_generation') == self._state['runtime_generation']
                    if valid and kind == 'claim_character':valid = payload.get('character_voice') == {'kind':'base'}
                    if valid and kind == 'prepare_voice':
                        from app.services.irodori_worker_settings import normalize_payload
                        expected = normalize_payload(dict(type=kind, reference=request.reference.protocol_payload()))['reference']
                        valid = payload.get('reference') == expected
                    if valid and kind == 'generate':
                        valid = (not {'reference','reference_audio','reference_revision','no_ref'} & payload.keys()
                                 and payload.get('prepared_voice_id') == self._state['binding'][0]
                                 and payload.get('output_path') == str(request.output_path)
                                 and payload.get('text') == self.config.text
                                 and normalize_settings(payload['settings']) == normalize_settings(self.config.settings))
                if not valid:return False
                self._state['sent'].add(kind)
                return True
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            return False

    def verification_scope(self, cancelled):
        return _CreatorLease(self, cancelled)

    def accept_wav_inspection(self, request, facts):
        with self._lock:
            if (not self.lease_current() or not self.request(request) or self._state.get('wav_inspection') is not None
                    or self.config.layout != 'hf-v1' or not facts or facts.get('frames',0) <= 0):return False
            self._state['wav_inspection'] = dict(facts)
            return True

    def tts_options(self):
        if not self.admitted():raise ValueError('trial is not admitted')
        config = self.config
        python, args, cwd, env = self.connection_recipe()
        return dict(tts_root=cwd, python_executable=python, worker_arguments=list(args), worker_cwd=cwd,
            worker_environment=dict(env), native_transport=True, local_worker_launch=self,
            fake_worker_launch=None, real_worker_launch=None, output_dir=config.root_path/'wav',
            start_timeout_ms=10000, preload_timeout_ms=config.operation_timeout_ms,
            generation_timeout_ms=config.operation_timeout_ms, shutdown_timeout_ms=2000)


def is_trial(value):
    return type(value) is PersonalLocalRealTrialLaunch


def local_launch_types():
    from app.services.personal_local_tts import PersonalLocalTtsLaunch
    return (PersonalLocalTtsLaunch, PersonalLocalRealTrialLaunch)


class _CreatorLease:
    """Retains the existing primitive's frame, not another resource owner."""
    def __init__(self, launch, cancelled):
        self.launch, self.cancelled = launch, cancelled
        self.creator = None
        self.closed = False

    def __enter__(self):
        from app.smoke.tts_entry_assets import retain_items
        if not self.launch.admitted():raise ValueError('current registered lease capability required')
        if self.creator is not None:raise ValueError('lease entry already consumed')
        self.creator = threading.get_ident()
        with self.launch._lock:
            if self.launch._state.get('lease_attempted'):raise ValueError('trial lease already attempted')
            self.launch._state['lease_attempted'] = True
            self.launch._state['lease_scope'] = self
        items = [dict(asdict(a), kind='raw') for a in (*self.launch.config.assets, self.launch._envelope)]
        inspect = None
        directories = ()
        os_dirs = ()
        if self.launch.config.layout == 'hf-v1':
            from app.services.personal_local_connection import inspect_layout, ConnectionRuntime
            inspect = lambda read_at: inspect_layout(self.launch.config, read_at)
            runtime = (ConnectionRuntime('synthetic', self.launch.config.root)
                       if self.launch.config.mode == 'synthetic' else ConnectionRuntime())
            items += runtime.inputs()
            directories = (*runtime.directories(),self.launch.config.root_path/'worker')
            os_dirs = runtime.os_directories()
        self.manager = retain_items(items, directories=directories, os_dirs=os_dirs,
            cancelled=lambda: self.cancelled() or not self.launch.admitted(), inspect=inspect)
        check = self.manager.__enter__()
        with self.launch._lock:self.launch._state['lease'] = True
        return check

    def __exit__(self, *error):
        if self.creator != threading.get_ident():raise ValueError('lease release requires exact creator')
        with self.launch._lock:
            if self.closed:raise ValueError('lease release already attempted')
            self.closed = True
            self.launch._state['lease'] = False
        result = self.manager.__exit__(*error)
        # On exception/UNKNOWN keep the original frame reachable; no success or
        # re-open/re-close is manufactured. Native creator remains responsible.
        with self.launch._lock:self.launch._state.pop('lease_scope', None)
        return result
