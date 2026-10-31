"""First-trial connection data, never execution authority or an installer.

Only declared local runtime families are trusted. No runtime inventory/PE view.
Synthetic contracts use an exact NativeTestGuard fixture layout, never real paths.
"""
from dataclasses import dataclass, asdict
import hashlib
import math
import os
from pathlib import Path

from app.services.personal_local_trial import canonical
from app.smoke.stage_b_assets import PUBLIC_ASSETS

PYTHON = r'C:\Users\aotog\AppData\Roaming\uv\python\cpython-3.10.20-windows-x86_64-none'
UPSTREAM = r'C:\onseiAi\Irodori-TTS'
SITE = r'C:\onseiAi\Irodori-TTS-cuda-demo\Lib\site-packages'
BIN = r'C:\onseiAi\Puella-Partner\outputs\real-tts-parent-runtime-v2\bin'
FFMPEG = r'C:\onseiAi\Puella-Smoke\dependencies\ffmpeg\btbn-n8.1.3-18-20261015-lgpl-shared\extracted\ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1\bin'
SONY_REVISION = 'a1c4d021905e0dc5b24be5f68db5fc4dba410ee1'
NOTICES = ('manifest.json', 'base-README.md', 'codec-README.md', 'tokenizer-README.md',
    'irodori-LICENSE.txt', 'tokenizer-upstream-LICENSE.txt', 'tokenizer-upstream-README.md',
    'dacvae-README.md', 'dacvae-code-LICENSE.txt', 'dacvae-copyright-source.txt', 'Apache-2.0.txt')
RECORDS = ('reference-rights.json', 'sony-license-facts.json', 'personal-local-decision.json')
LIMITS = (('worker', 1), ('session', 1), ('preload', 1), ('claim_character', 1),
          ('prepare_voice', 1), ('generate', 1), ('wav', 1), ('restart', 0), ('play', 0))
# Explicit family trust, including transitive local dependencies. Missing names
# stop instead of discovering/adding packages at runtime. This is not a file pin.
IMPORTS = frozenset(('irodori_tts torch torchaudio torchcodec transformers tokenizers safetensors '
    'dacvae huggingface_hub librosa numpy scipy accelerate silentcipher soundfile numba llvmlite '
    'yaml packaging filelock fsspec requests urllib3 certifi charset_normalizer idna tqdm regex '
    'PIL einops audiotools audiotools_data pyloudnorm julius typing_extensions psutil cffi _cffi_backend '
    'decorator lazy_loader msgpack pooch platformdirs joblib sklearn threadpoolctl soxr pydub '
    'datasets dill multiprocess xxhash pyarrow pandas dateutil pytz tzdata six sympy mpmath '
    'networkx jinja2 markupsafe beartype protobuf google av').split())


def lexical(path):
    from app.smoke.tts_source_pin import lexical_path
    return lexical_path(path)


@dataclass(frozen=True)
class ConnectionRuntime:
    scope: str = 'reviewed'
    fixture: str = ''
    version: str = '3.10.20'
    abi: str = 'cp310-cp310-win_amd64'

    def validate(self):
        if self.version != '3.10.20' or self.abi != 'cp310-cp310-win_amd64':
            raise ValueError('fixed runtime ABI required')
        if self.scope == 'reviewed':
            if self.fixture:raise ValueError('reviewed runtime cannot select fixture')
        elif self.scope == 'synthetic':
            from app.smoke.paths import normalized_absolute, check_path
            root = normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
            fixture = lexical(self.fixture)
            if fixture == root or not fixture.is_relative_to(root):raise ValueError('guarded runtime required')
            check_path(fixture)
        else:raise ValueError('runtime scope refused')
        return self

    @property
    def locations(self):
        self.validate()
        if self.scope == 'reviewed':
            python, upstream, site, system = Path(PYTHON), Path(UPSTREAM), Path(SITE), Path(r'C:\Windows')
            dlls = (python, Path(BIN), site/'torch/lib', site/'torchcodec', Path(FFMPEG))
        else:
            root = Path(self.fixture)/'runtime'
            python, upstream, site, system = root/'python', root/'upstream', root/'site', root/'windows'
            dlls = (python, root/'bin', site/'torch/lib', site/'torchcodec', root/'ffmpeg')
        return python, upstream, site, system, dlls

    def resolve(self, config):
        """Pure fixed recipe; neither the witness nor this result is a launch grant."""
        config.validate()
        if config.layout != 'hf-v1':raise ValueError('connection layout required')
        python, upstream, site, system, dlls = self.locations
        if self.scope == 'reviewed':
            repo = Path(__file__).resolve().parents[2]
            if any(config.root_path == p or config.root_path.is_relative_to(p) or p.is_relative_to(config.root_path)
                   for p in (python,upstream,site,system,repo)):
                raise ValueError('dedicated trial root required')
        from app.services.personal_local_trial import TrialRuntimeTarget
        target = TrialRuntimeTarget(str(python/'python.exe'), str(upstream), str(site), str(system))
        recipe = target.recipe(config.root_path)
        return dict(command=(recipe[0], *recipe[1]), cwd=recipe[2], environment=recipe[3],
            upstream=str(upstream), site=str(site), stdlib=str(python), dlls=tuple(map(str, dlls)),
            version=self.version, abi=self.abi)

    def inputs(self):
        python = self.locations[0]
        hashes = ('f6b63c94be28804775ed65c067c51fa0c076d35fb091ebca04841252a2201ea5',
                  '0aca066bafb92dac1b0d301dfe38e9f7aec75e1d5fb580b01e2b912b8bc4fba2')
        sizes = (91648,4546048)
        if self.scope == 'synthetic':
            data = b'puella-synthetic-python'
            hashes, sizes = (hashlib.sha256(data).hexdigest(),)*2, (len(data),)*2
        return [dict(role='runtime',kind='raw',path=str(python/name),size=size,sha256=digest)
                for name,size,digest in zip(('python.exe','python310.dll'),sizes,hashes)]

    def directories(self):
        python, upstream, site, system, dlls = self.locations
        return tuple(dict.fromkeys((python,python/'Lib',python/'DLLs',upstream,site,system,*dlls)))

    def os_directories(self):
        return (self.locations[3],)


def layout(root):
    """Exact new-trial role/path map. No copy, global fallback, arbitrary asset."""
    root = lexical(root)
    hub = root/'cache/hf/hub'
    result = {hub/a.relative:a.role for a in PUBLIC_ASSETS}
    result.update({hub/a.relative.parts[0]/'refs/main':a.role for a in PUBLIC_ASSETS})
    result.update({root/'Models/44_1_khz/73999_iteration'/n:'sony'
                   for n in ('enc_c.ckpt','dec_c.ckpt','dec_m_0.ckpt','hparams.yaml')})
    result[root/'assets/reference.wav'] = 'reference'
    result.update({root/'licenses/stage-b-v1'/n:'notice' for n in NOTICES})
    result.update({root/'licenses'/n:'notice' for n in RECORDS})
    return result


def subject(config):
    """Records bind inputs without hashing themselves (no self-reference)."""
    return hashlib.sha256(canonical(dict(root=config.root, trial_id=config.trial_id,
        runtime_id=config.runtime_id, text=config.text, settings=config.settings,
        worker_lifetime=config.worker_lifetime, session_ready=config.session_ready,
        operation_timeout_ms=config.operation_timeout_ms,
        assets=[asdict(a) for a in config.assets if a.role != 'notice']))).hexdigest()


def expected_records(config):
    binding = subject(config)
    return dict(zip(RECORDS, map(canonical, (
        dict(kind='reference-rights', subject=binding, declaration='self-recorded-own-voice',
             purpose='one-local-conditioning-and-generation', playback=False, retention_days=7),
        dict(kind='sony-facts', subject=binding, revision=SONY_REVISION,
             license_status='UNKNOWN', prohibition_status='NOT_CONFIRMED'),
        dict(kind='personal-decision', subject=binding, decision='accept-limited-technical-trial-risk',
             is_license=False, is_execution_authorization=False, single_user_pc=True,
             publish=False, share=False, distribute=False, sell=False),
    ))))


def validate_layout(config):
    expected = layout(config.root)
    if len(config.assets) != len(expected) or {lexical(a.path):a.role for a in config.assets} != expected:
        raise ValueError('fixed connection assets required')
    if config.mode == 'real-disabled':
        pins = {Path(a.path):a for a in config.assets}
        for asset in PUBLIC_ASSETS:
            actual = pins[config.root_path/'cache/hf/hub'/asset.relative]
            if (actual.size, actual.sha256) != (asset.size, asset.sha256):
                raise ValueError('reviewed public asset identity required')
    pins = {Path(a.path):a for a in config.assets}
    for asset in PUBLIC_ASSETS:
        actual = pins[config.root_path/'cache/hf/hub'/asset.relative.parts[0]/'refs/main']
        if (actual.size,actual.sha256) != (40,hashlib.sha256(asset.revision.encode('ascii')).hexdigest()):
            raise ValueError('exact HF reference identity required')
    for name, data in expected_records(config).items():
        actual = pins[config.root_path/'licenses'/name]
        if (actual.size, actual.sha256) != (len(data), hashlib.sha256(data).hexdigest()):
            raise ValueError('trial rights record binding refused')
    required = dict(base=pins[config.root_path/'licenses/stage-b-v1/base-README.md'].sha256,
        codec=pins[config.root_path/'licenses/stage-b-v1/codec-README.md'].sha256,
        tokenizer=pins[config.root_path/'licenses/stage-b-v1/tokenizer-README.md'].sha256,
        reference=pins[config.root_path/'licenses/reference-rights.json'].sha256,
        sony=pins[config.root_path/'licenses/sony-license-facts.json'].sha256)
    if dict(config.rights) != required:raise ValueError('fixed rights roles required')


def inspect_layout(config, read_at):
    """Called inside existing retain_items on its creator and original HANDLEs."""
    config.validate()
    for asset in PUBLIC_ASSETS:
        path = config.root_path/'cache/hf/hub'/asset.relative.parts[0]/'refs/main'
        if read_at(path, 0, 40) != asset.revision.encode('ascii'):
            raise ValueError('HF revision mismatch')
    for name, data in expected_records(config).items():
        if read_at(config.root_path/'licenses'/name, 0, len(data)) != data:
            raise ValueError('rights record content refused')
    # Bounded input-tree census, never a runtime inventory. Holding ancestors
    # prevents replacing them; newly added/unexpected inputs cause refusal.
    wanted = set(layout(config.root))
    found, stack, count = set(), [(config.root_path/p, 0) for p in ('cache/hf','Models','assets','licenses')], 0
    from app.smoke.paths import check_path
    while stack:
        directory, depth = stack.pop()
        if depth > 10:raise ValueError('input depth refused')
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > 128:raise ValueError('input census refused')
                path = Path(entry.path)
                check_path(path)
                if entry.is_dir(follow_symlinks=False):
                    if not any(path in p.parents for p in wanted):raise ValueError('input directory collision')
                    stack.append((path, depth+1))
                elif entry.is_file(follow_symlinks=False):found.add(path)
                else:raise ValueError('input type refused')
    if found != wanted:raise ValueError('input collision or missing asset')


@dataclass(frozen=True)
class TrialApprovalSpec:
    """Reviewable approval data. There is no execution-authority factory here."""
    config_sha256: str
    runtime: ConnectionRuntime
    not_before: float
    not_after: float
    limits: tuple = LIMITS

    def validate_for(self, config, now):
        if type(self.runtime) is not ConnectionRuntime:raise ValueError('exact approval runtime required')
        config.validate()
        self.runtime.validate()
        if (type(self.runtime) is not ConnectionRuntime or config.layout != 'hf-v1'
                or self.config_sha256 != hashlib.sha256(config.to_bytes()).hexdigest()
                or self.limits != LIMITS
                or type(self.limits) is not tuple or any(type(k) is not str or type(v) is not int for k,v in self.limits)
                or any(type(t) not in (int,float) or not math.isfinite(t)
                       for t in (now,self.not_before,self.not_after))
                or not 0 < self.not_after-self.not_before <= 1800
                or not self.not_before <= now < self.not_after):
            raise ValueError('trial approval spec refused')
        if self.runtime.scope == 'reviewed':
            if config.mode != 'real-disabled':raise ValueError('fake cannot approve real runtime')
            recipe = self.runtime.resolve(config)
            if config.runtime is None or config.runtime.recipe(config.root_path) != (
                    recipe['command'][0], list(recipe['command'][1:]), recipe['cwd'], recipe['environment'],
                    recipe['upstream'], recipe['site']):
                raise ValueError('approval runtime target mismatch')
        elif config.mode != 'synthetic':raise ValueError('synthetic approval only')
        return self


def require_real_authorization(authorization):
    from app.services.personal_local_authority import require_real
    return require_real(authorization)


def validate_real_issuance(config=None, spec=None, authorization=None, *, now=None):
    approval=require_real_authorization(authorization)  # Before touching caller data/I/O.
    from app.services.personal_local_trial import PersonalLocalRealTrialConfig
    if (type(config) is not PersonalLocalRealTrialConfig or config.mode != 'real-disabled'
            or type(spec) is not TrialApprovalSpec or type(spec.runtime) is not ConnectionRuntime
            or spec.runtime.scope != 'reviewed'):raise ValueError('exact reviewed approval required')
    if approval._state['config'] != config.to_bytes() or approval._state['spec'] != spec:
        raise ValueError('source approval mismatch')
    spec.validate_for(config, approval._clock() if now is None else now)
    return approval
