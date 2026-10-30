"""Offline real-entry contract. Source seal stays closed in this revision.

No environment variable, JSON field, or recipe can authorize real execution.
Import is stdlib-only. Dependency bindings are tested with synthetic modules.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import json

# Only a separately reviewed source diff may fill this. A candidate/JSON/env
# cannot become its own authority. This revision authorizes no real target.
_APPROVED_REAL_PIN = None


def canonical(plan):
    return json.dumps(plan,sort_keys=True,allow_nan=False,separators=(',',':')).encode()


class RealTtsNotAuthorized(RuntimeError):
    def __init__(self): super().__init__("real TTS execution not authorized")


@dataclass(frozen=True, repr=False)
class _LaunchFacts:
    """Pure facts about immutable bytes, never file custody or authority."""
    start: datetime
    end: datetime
    command: tuple
    cwd: Path
    environment: tuple
    source_bytes: bytes


@dataclass(frozen=True)
class RealTtsLaunch:
    """Offline immutable candidate, never an execution capability."""
    plan_bytes: bytes
    _facts: _LaunchFacts | None = field(default=None, init=False, compare=False, repr=False)

    def __post_init__(self):
        if type(self.plan_bytes) is not bytes:raise ValueError('immutable canonical pin required')

    def admitted(self):
        facts=self._facts
        source=_APPROVED_REAL_PIN
        if not self._same_source(source,facts):
            return False
        try:
            if facts is None:
                plan=json.loads(self.plan_bytes)
                if canonical(plan)!=self.plan_bytes:return False
                _validate_plan(plan,now=datetime.now(timezone.utc),verify_files=False)
                start,end=(datetime.strptime(plan[k],'%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
                           for k in ('started_utc','expires_utc'))
                facts=_LaunchFacts(start,end,(plan['interpreter'],*plan['argv']),Path(plan['cwd']),
                                   tuple(sorted((k.upper(),v) for k,v in plan['environment'].items())),source)
                # Concurrent first readers may derive the same immutable facts.
                # No successful admission, mutable plan or physical check is cached.
                object.__setattr__(self,'_facts',facts)
            # Compilation can consume time or synchronously revoke the source.
            # Both clocks bounds and current source remain live at every call.
            return (self._same_source(_APPROVED_REAL_PIN,facts)
                    and facts.start<=datetime.now(timezone.utc)<facts.end)
        except Exception:
            return False

    def _same_source(self, source, facts):
        # A fresh source snapshot must still be the exact immutable bytes.
        # Retained reference identity proves content equality; changed objects
        # still require full comparison. Never use an id/digest or mutable bytes.
        return (type(source) is bytes
                and (facts is not None and source is facts.source_bytes or source==self.plan_bytes))

    def matches(self, command, cwd, environment):
        if not self.admitted(): return False
        facts=self._facts
        return (tuple(command)==facts.command and Path(cwd)==facts.cwd
                and len(environment)==len(facts.environment)
                and tuple(sorted((k.upper(),v) for k,v in environment.items()))==facts.environment
                and self.admitted())

    def tts_options(self):
        plan=json.loads(self.plan_bytes)
        return dict(tts_root=Path(plan['upstream']),python_executable=Path(plan['interpreter']),
                    worker_arguments=list(plan['argv']),worker_cwd=Path(plan['cwd']),
                    worker_environment=dict(plan['environment']),native_transport=True,real_worker_launch=self,
                    generation_timeout_ms=plan['timeouts']['generate'],preload_timeout_ms=plan['timeouts']['preload'],
                    start_timeout_ms=plan['timeouts']['start'],shutdown_timeout_ms=plan['timeouts']['shutdown'])

    def remaining_seconds(self):
        if not self.admitted():raise RealTtsNotAuthorized()
        expires=self._facts.end
        return max(0,(expires-datetime.now(timezone.utc)).total_seconds())

    @property
    def prepared_startup(self):
        try:
            plan=json.loads(self.plan_bytes)
            return type(plan) is dict and type(plan.get('version')) is int and plan['version'] in (5,6) and plan.get('startup_contract')=='prepared-lease-v1'
        except Exception:return False

    def verification_scope(self, cancelled):
        """Entered only on the existing native creator thread, never the GUI."""
        from contextlib import contextmanager
        @contextmanager
        def held():
            if not self.admitted():raise RealTtsNotAuthorized()
            from app.smoke.tts_entry_assets import retain_inventory, asset_inventory
            from app.smoke.tts_entry_policy import retain_scratch
            plan=json.loads(self.plan_bytes)
            from app.smoke.tts_runtime_dependencies import worker_runtime_inspector
            snapshots={}
            extra = (dict(snapshots=lambda values:snapshots.update(values))
                     if plan.get('version')==6 else {})
            inspector = (worker_runtime_inspector(plan,held=lambda:snapshots)
                         if plan.get('version')==6 else worker_runtime_inspector(plan))
            with retain_inventory(plan,cancelled=cancelled,require_active=True,
                                  inspect=inspector,**extra) as retained:
                asset_inventory(plan,cancelled=cancelled)
                with retain_scratch(plan):
                    if cancelled() or not self.admitted():raise RealTtsNotAuthorized()
                    def recheck():
                        if cancelled() or not self.admitted():raise RealTtsNotAuthorized()
                        retained()
                        asset_inventory(plan,cancelled=cancelled)
                        from app.smoke.tts_entry_policy import scratch_roots
                        if any(list(p.iterdir()) for p in scratch_roots(plan)):
                            raise ValueError('fresh empty scratch required before start')
                        if cancelled() or not self.admitted():raise RealTtsNotAuthorized()
                    yield recheck
        return held()


def validate_plan(plan, *, now, verify_files=True):
    """Validate a supplied offline candidate; never grants launch authority."""
    _validate_plan(plan,now=now,verify_files=verify_files)
    return RealTtsLaunch(canonical(plan))


def _validate_plan(plan, *, now, verify_files):
    """Complete validation without constructing another launch or caching I/O."""
    fields = {"version","scope","started_utc","expires_utc","commit","root","evidence",
              "interpreter","entry","argv","cwd","environment","files","gpu","voice",
              "timeouts","limits","rights","rights_records","activation_diff","reseal_diff","pin","repo","upstream","site_packages","text_sha256"}
    if type(plan) is not dict or type(plan.get('version')) is not int or plan['version'] not in (3,4,5,6):
        raise ValueError("real TTS candidate schema mismatch")
    personal=plan['version'] in (4,5,6)
    prepared=plan['version'] in (5,6)
    trusted=plan['version']==6
    expected_fields=fields | ({'personal_local'} if personal else set()) | ({'startup_contract'} if prepared else set()) | ({'runtime_contract'} if trusted else set())
    if set(plan)!=expected_fields:
        raise ValueError("real TTS candidate schema mismatch")
    if prepared and plan['startup_contract'] != 'prepared-lease-v1':
        raise ValueError('prepared startup contract mismatch')
    scope='real-tts-first'
    if personal:
        from app.smoke.tts_personal_contract import SCOPE
        scope=SCOPE
    if plan["scope"] != scope or not re.fullmatch(r"[0-9a-f]{40}",plan["commit"]):
        raise ValueError("candidate target mismatch")
    if type(plan['text_sha256']) is not str or not re.fullmatch('[0-9a-f]{64}',plan['text_sha256']):raise ValueError('candidate text pin missing')
    start,end = (datetime.strptime(plan[k],"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                 for k in ("started_utc","expires_utc"))
    if now.tzinfo is None or not start <= now < end or not 0 < (end-start).total_seconds() <= 3600:
        raise ValueError("candidate window unavailable")
    from app.smoke.tts_source_pin import lexical_path
    root=lexical_path(plan['root']); evidence=lexical_path(plan['evidence'])
    if not root.is_absolute() or not evidence.is_absolute() or root==evidence:
        raise ValueError("candidate roots invalid")
    for key in ("interpreter","entry","cwd","pin","repo","upstream","site_packages"):
        lexical_path(plan[key])
    if Path(plan['entry'])!=Path(plan['repo'])/'app/smoke/worker_bootstrap.py':
        raise ValueError('fixed real entry required')
    if (Path(plan['pin'])!=root/'real-tts-pin.json' or Path(plan["cwd"]) != root/"worker"
            or plan["argv"] != ["-I","-S","-B",plan["entry"],"--reviewed-real",str(root),plan['pin']]):
        raise ValueError("candidate command mismatch")
    limits={"worker":1,"runtime":1,"preload":1,"claim":1,"prepare":1,"generate":1,"play":1,"api":0,"credential":0}
    if plan["limits"] != limits or any(type(v) is not int for v in plan["limits"].values()):
        raise ValueError("candidate limits mismatch")
    expected_rights={"base":True,"codec":True,"tokenizer":True,"sony":'UNKNOWN' if personal else True,"reference":True}
    if (plan["gpu"] != {"device":"cuda:0","precision":"bf16"}
            or canonical(plan['rights'])!=canonical(expected_rights)):
        raise ValueError("candidate prerequisites incomplete")
    env=plan["environment"]
    required={"HF_HUB_OFFLINE":"1","TRANSFORMERS_OFFLINE":"1","HF_HUB_DISABLE_TELEMETRY":"1"}
    if trusted:
        required['TORCH_DEVICE_BACKEND_AUTOLOAD']='0'
    paths={"HOME","USERPROFILE","TEMP","TMP","HF_HOME","TORCH_HOME","NUMBA_CACHE_DIR"}
    if type(env) is not dict or set(env) != set(required)|paths|{"SystemRoot","WINDIR","PATH"}:
        raise ValueError("candidate environment mismatch")
    if any(env.get(k)!=v for k,v in required.items()) or any(not lexical_path(env[k]).is_relative_to(root) for k in paths):
        raise ValueError("candidate isolation mismatch")
    layout=dict(HOME='home',USERPROFILE='home',TEMP='tmp',TMP='tmp',HF_HOME='cache/hf',
                TORCH_HOME='cache/torch',NUMBA_CACHE_DIR='cache/numba')
    if any(Path(env[k])!=root/v for k,v in layout.items()):
        raise ValueError('dedicated cache layout mismatch')
    for key in ('SystemRoot','WINDIR'):lexical_path(env[key],min_parts=2)
    expected_timeouts={"start":10000,"preload":600000,"claim":600000,"prepare":600000,"generate":600000,"shutdown":2000,"kill":1000,"cleanup":10000,"drain":2000}
    if prepared:
        expected_timeouts.update(asset_prepare=300000,prepared_hold=5000,session_ready=1200000)
    if plan["timeouts"] != expected_timeouts or any(type(v) is not int for v in plan['timeouts'].values()): raise ValueError("candidate timeouts mismatch")
    if type(plan["voice"]) is not dict or set(plan["voice"]) != {"reference","settings","lora"} or plan["voice"]["lora"] is not None:
        raise ValueError("candidate voice mismatch")
    if Path(plan["voice"]["reference"]) != root/"assets/reference.wav": raise ValueError("candidate reference mismatch")
    if not plan["activation_diff"] or not plan["reseal_diff"]: raise ValueError("candidate review missing")
    files=plan["files"]
    if type(files) is not list or not files: raise ValueError("candidate file pins missing")
    roles=set(); seen=set()
    # One immutable expected byte string per physical scan. Each file still
    # receives its own real check; no hash/identity/custody result is cached.
    pin_bytes = canonical(plan) if verify_files else None
    for item in files:
        if type(item) is not dict or set(item)!={"role","path","size","sha256","kind"}: raise ValueError("candidate file pin malformed")
        path=lexical_path(item['path'])
        if path==Path(plan['pin']) or path in seen or type(item["size"]) is not int or item["size"]<0:
            raise ValueError("candidate file pin ambiguous")
        allowed_roles={'interpreter','entry','source','dependency','dll','base','codec','tokenizer','hub_ref','sony','reference','notice'}
        if item['role'] not in allowed_roles or not re.fullmatch('[0-9a-f]{64}', item['sha256']):
            raise ValueError('candidate file pin malformed')
        target=Path(plan['repo'])/'app/smoke/tts_real_entry.py'
        if item['kind'] != ('seal' if path==target else 'raw') or path==target and item['role']!='source':
            raise ValueError('fixed source normalization required')
        seen.add(path); roles.add(item["role"])
        if verify_files:
            from app.smoke.stage_b_dependencies import dependency_path
            dependency_path(path)
            from app.smoke.tts_entry_assets import check_item
            check_item(path,item,pin_bytes)
    if not {"interpreter","entry","source","dependency","dll","base","codec","tokenizer","sony","reference","notice"} <= roles:
        raise ValueError("candidate dependency closure incomplete")
    for role,target in (('interpreter',plan['interpreter']),('entry',plan['entry']),('reference',plan['voice']['reference'])):
        pins=[p for p in files if p['role']==role]
        if len(pins)!=1 or Path(pins[0]['path'])!=Path(target):raise ValueError('candidate role target mismatch')
    from app.smoke.tts_entry_assets import asset_inventory
    asset_inventory(plan,inspect=verify_files)
    from app.smoke.tts_source_pin import verify_transitions
    verify_transitions(plan)
    from app.smoke.tts_entry_policy import check_scratch_disjoint
    check_scratch_disjoint(plan)
    records=plan['rights_records']
    if type(records) is not dict or set(records)!=set(plan['rights']):
        raise ValueError('rights evidence incomplete')
    notices={p['path'] for p in files if p['role']=='notice'}
    if any(type(p) is not str or p not in notices for p in records.values()):
        raise ValueError('rights evidence not pinned')
    if personal:
        from app.smoke.tts_personal_contract import validate_personal
        validate_personal(plan)
    if trusted:
        from app.smoke.tts_runtime_trust import validate_runtime_contract
        validate_runtime_contract(plan)


def match_target(plan,command,cwd,environment,*,source_pin,now):
    """Same fixed matching at every boundary; expected inventory is code-owned."""
    if type(source_pin) is not bytes or canonical(plan)!=source_pin:return False
    validate_plan(plan,now=now,verify_files=False)
    return (tuple(command)==(plan['interpreter'],*plan['argv']) and Path(cwd)==Path(plan['cwd'])
            and len(environment)==len(plan['environment'])
            and {k.upper():v for k,v in environment.items()}=={k.upper():v for k,v in plan['environment'].items()})


def match_request(plan,view,phase_orders,*,consume_order=None):
    """Scalar phase receipts belong to TtsService; no second owner/authority.

    Pure predicate/commit used by the closed real branch and Synthetic tests.
    A completed/failed phase is never refunded; request-id reuse grants nothing.
    """
    kind=view['kind'];order=view['order']
    if kind not in {'preload','claim','prepare','generate'} or not view['explicit']:return False
    if kind in phase_orders and (not order or phase_orders[kind]!=order):return False
    if kind=='claim':valid=view['base']
    else:
        valid=view['reference']==plan['voice']['reference']
        if kind in {'prepare','generate'}:valid=valid and view['settings']==plan['voice']['settings'] and not view['fallback']
        if kind=='generate':valid=valid and view['text_sha256']==plan['text_sha256']
    if not valid:return False
    if consume_order is not None:
        if type(consume_order) is not int or consume_order<=0 or kind in phase_orders:return False
        phase_orders[kind]=consume_order
    return True


def bind_dependencies(tokenizer_module, watermark_module, tokenizer_snapshot, *, importer,observe=lambda event:None):
    """Reuse upstream wrapper and original watermark backend; no imports/load."""
    wrapper=tokenizer_module.PretrainedTextTokenizer
    from app.smoke.stage_b_tokenizer import LocalFastTokenizer
    fast = LocalFastTokenizer(wrapper, importer=importer)
    def local(cls, repo_id, add_bos=True, local_files_only=False):
        if repo_id != "llm-jp/llm-jp-3-150m": raise ValueError("tokenizer target mismatch")
        return fast.from_pretrained(tokenizer_snapshot,add_bos=add_bos,local_files_only=True)
    wrapper.from_pretrained=classmethod(local)
    watermarker=watermark_module.SilentCipherWatermarker
    load=watermarker._load_backend
    def required_backend(**kwargs):
        result=load(**kwargs)
        if result is None: raise RuntimeError("watermark backend unavailable")
        return result
    watermarker._load_backend=staticmethod(required_backend)
    encode=watermarker.encode_batch
    def checked_encode(self,audios,*,sample_rate):
        if not self.ready or not audios or not all(a.numel()>0 for a in audios):
            raise RuntimeError('watermark encode prerequisites unavailable')
        result=encode(self,audios,sample_rate=sample_rate)
        if len(result)!=len(audios) or not all(a.numel()>0 for a in result):
            raise RuntimeError('watermark encode incomplete')
        observe('watermark_encoded')  # no audio/body/paths in diagnostic
        return result
    watermarker.encode_batch=checked_encode


def configure_and_run(worker, engine, streams):
    """Existing protocol only; synthetic module injection verifies entry order."""
    worker._configure_standard_streams(*streams)
    worker.run_worker(*streams,engine_factory=engine)


def assemble_entry(plan,*,source_pin,now,bindings):
    """Offline-testable assembly, no alternate engine/protocol or authority."""
    if not match_target(plan,*bindings.process_context(),source_pin=source_pin,now=now):
        raise RealTtsNotAuthorized()
    # Source-gated product policy; Stage B diagnostic default stays unchanged.
    if bindings.establish_isolation(plan) is not True:raise RealTtsNotAuthorized()
    with bindings.dependency_scope(plan):
        tokenizer=bindings.import_module('irodori_tts.tokenizer')
        watermark=bindings.import_module('irodori_tts.watermark')
        snapshots={Path(p['path']).parent for p in plan['files'] if p['role']=='tokenizer'}
        if len(snapshots)!=1:raise ValueError('tokenizer snapshot ambiguous')
        bind_dependencies(tokenizer,watermark,snapshots.pop(),importer=bindings.import_module,observe=bindings.observe)
        engine=bindings.import_module('irodori_tts.voice_engine').VoiceEngine
        worker=bindings.import_module('irodori_tts.local_worker')
        configure_and_run(worker,engine,bindings.streams)


class _EntryBindings:
    def __init__(self):
        self._check()
        import sys
        self.streams=(sys.stdin,sys.stdout,sys.stderr)
    def process_context(self):
        self._check()
        import sys,os
        return ((str(Path(sys.executable).resolve()),'-I','-S','-B',*sys.argv),Path.cwd(),dict(os.environ))
    def establish_isolation(self,plan):
        self._check(plan)
        from app.smoke.stage_b_child import install_guard
        from app.smoke.tts_entry_policy import ProductReadPolicy
        import sys
        self._policy=ProductReadPolicy(canonical(plan))
        self._loader=None
        if plan.get('version')==6:
            from app.smoke.tts_trusted_loader import prepare_loader_bootstrap, TrustedLoaderAdapter
            bootstrap=prepare_loader_bootstrap(canonical(plan))
            self._loader=TrustedLoaderAdapter(self._policy,bootstrap)
        install_guard(Path(plan['root']),[Path(plan[k]) for k in ('root','repo','upstream','site_packages')]+[Path(sys.base_prefix)],
                      real=True,model_files=[Path(p['path']) for p in plan['files']],
                      product_policy=self._policy)
        return True
    def dependency_scope(self,plan):
        self._check(plan)
        from contextlib import contextmanager,ExitStack
        @contextmanager
        def scope():
            self._check(plan)
            import sys,os
            from app.smoke.tts_entry_assets import retain_inventory
            from app.smoke.tts_runtime_dependencies import worker_runtime_inspector
            before=list(sys.path)
            with ExitStack() as stack:
                try:
                    trusted=plan.get('version')==6
                    snapshots={}
                    accepted=[]
                    def bind(evidence):
                        self._policy.bind_runtime(evidence.ledger,trusted_runtime=evidence)
                        accepted.append(evidence)
                    inspector = (worker_runtime_inspector(plan,accept=bind,held=lambda:snapshots)
                                 if trusted else worker_runtime_inspector(plan,accept=self._policy.bind_runtime))
                    extra=dict(snapshots=lambda values:snapshots.update(values)) if trusted else {}
                    recheck=stack.enter_context(retain_inventory(plan,require_active=True,
                        inspect=inspector,**extra))
                    from app.smoke.tts_entry_assets import asset_inventory
                    asset_inventory(plan)
                    from app.smoke.tts_entry_policy import retain_scratch
                    stack.enter_context(retain_scratch(plan,policy=self._policy))
                    if trusted:
                        if self._loader is None or len(accepted)!=1:raise RealTtsNotAuthorized()
                        stack.enter_context(self._loader.installed())
                        stack.enter_context(self._loader.activate(accepted[0],recheck=recheck))
                    bounded=plan.get('version')==6 and plan.get('runtime_contract',{}).get('id') in {
                        'personal-local-bounded-runtime-v2', 'personal-local-bounded-runtime-v3', 'personal-local-bounded-runtime-v4', 'personal-local-bounded-runtime-v5'}
                    dll_roots = ({str(p) for k,p in accepted[0].ledger.searches if k=='dll'} if bounded else
                                 {str(Path(p['path']).parent) for p in plan['files'] if p['role']=='dll'})
                    for path in sorted(dll_roots):
                        stack.enter_context(os.add_dll_directory(path))
                    if bounded:
                        from app.smoke.tts_bounded_runtime import BoundedRuntimeView
                        stack.enter_context(BoundedRuntimeView(accepted[0],recheck,
                            authorized=self._policy.authorized).installed())
                    else:
                        sys.path[:]=[plan[k] for k in ('site_packages','repo','upstream')]+before
                    yield
                finally:
                    self._policy.unbind_runtime()
                    sys.path[:]=before
        return scope()
    def import_module(self,name):
        self._check()
        from importlib import import_module
        return import_module(name)
    @staticmethod
    def _check(plan=None):
        if _APPROVED_REAL_PIN is None or plan is not None and canonical(plan)!=_APPROVED_REAL_PIN:
            raise RealTtsNotAuthorized()
        validate_plan(json.loads(_APPROVED_REAL_PIN),now=datetime.now(timezone.utc),verify_files=False)
    @staticmethod
    def observe(event):
        _EntryBindings._check()
        if event!='watermark_encoded':raise ValueError('unknown diagnostic event')
        import sys
        from app.smoke.tts_diagnostics import WATERMARK_MARKER
        sys.stderr.write(WATERMARK_MARKER)
        sys.stderr.flush()


def main(*arguments):
    # Gate before file/identity/OS operations or dependency imports.
    if _APPROVED_REAL_PIN is None:raise RealTtsNotAuthorized()
    plan=json.loads(_APPROVED_REAL_PIN)
    if list(arguments)!=['--reviewed-real',plan['root'],plan['pin']]:raise RealTtsNotAuthorized()
    # dependency_scope validates and retains the exact plan file before any
    # dependency import. No body read through an unchecked early path alias.
    assemble_entry(plan,source_pin=_APPROVED_REAL_PIN,now=datetime.now(timezone.utc),bindings=_EntryBindings())
