"""Personal Local TTS v1: explicit configuration, Fake-only execution authority.

The managed runtime is trusted, not inventoried. No real-runtime activation API
exists in this version. Neither JSON nor an environment flag grants execution.
"""
from dataclasses import dataclass
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def _target():
    from app.services.tts_native_transport import native_fake_options
    python, args, cwd, env = native_fake_options()
    return python, args, cwd, env


def _runtime_id():
    python, args, cwd, env = _target()
    return hashlib.sha256(_canonical([str(python), args, str(cwd), env])).hexdigest()


@dataclass(frozen=True, slots=True)
class PersonalLocalTtsConfig:
    """Only public, bounded configuration; never a command or a real grant."""
    root: Path
    runtime_id: str
    worker_lifetime: int = 14400
    session_ready: int = 1200
    operation_timeout_ms: int = 10000
    mode: str = 'guarded-fake'

    def validate(self):
        from app.smoke.paths import normalized_absolute, check_path
        fixture = normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
        root = normalized_absolute(self.root)
        if (root == fixture or not root.is_relative_to(fixture)
                or self.mode != 'guarded-fake' or self.runtime_id != _runtime_id()):
            raise ValueError('local TTS target refused; real execution is NO-GO')
        check_path(root)
        for value, limit in ((self.worker_lifetime, 86400), (self.session_ready, 1200),
                             (self.operation_timeout_ms, 600000)):
            if type(value) is not int or not 0 < value <= limit:
                raise ValueError('local TTS timeout refused')
        return self

    def to_bytes(self):
        return _canonical(dict(version=1, purpose='personal-local-tts', mode=self.mode,
            root=str(self.root), runtime_id=self.runtime_id, worker_lifetime=self.worker_lifetime,
            session_ready=self.session_ready, operation_timeout_ms=self.operation_timeout_ms))

    @classmethod
    def from_bytes(cls, raw):
        if type(raw) is not bytes or len(raw) > 16384:
            raise ValueError('bounded local configuration required')
        value = json.loads(raw)
        if (type(value) is not dict or value.pop('version', None) != 1
                or value.pop('purpose', None) != 'personal-local-tts'
                or set(value) != {'root', 'runtime_id', 'worker_lifetime', 'session_ready', 'operation_timeout_ms', 'mode'}):
            raise ValueError('local configuration refused')
        config = cls(**dict(value, root=Path(value['root']))).validate()
        if config.to_bytes() != raw:
            raise ValueError('canonical local configuration required')
        return config

    @classmethod
    def offline(cls, root, **timeouts):
        return cls(Path(root), _runtime_id(), **timeouts).validate()


_OFFLINE_ISSUER = object()


class PersonalLocalTtsLaunch:
    """Revocable process-local capability, bound to immutable configuration.

    issue_offline is deliberately limited to the fixed guarded stdlib Fake.
    Revocation/expiry stops new work and the live native owner; it never releases
    WAV, pipe, process or thread responsibilities. No automatic grant renewal.
    """
    def __init__(self, config, *, _issuer=None, valid_for=3600, clock=time.monotonic):
        if _issuer is not _OFFLINE_ISSUER or type(config) is not PersonalLocalTtsConfig:
            raise ValueError('explicit offline issuance required')
        config.validate()
        if type(valid_for) not in (int, float) or not math.isfinite(valid_for) or not 0 < valid_for <= 86400:
            raise ValueError('bounded authorization required')
        self._bytes = config.to_bytes()
        self._clock = clock
        self._issued = clock()
        if type(self._issued) not in (int, float) or not math.isfinite(self._issued):
            raise ValueError('finite authorization clock required')
        self._expires = self._issued + valid_for
        self._revoked = False
        self._lock = threading.RLock()

    @classmethod
    def issue_offline(cls, config, **options):
        return cls(config, _issuer=_OFFLINE_ISSUER, **options)

    @property
    def config(self):
        return PersonalLocalTtsConfig.from_bytes(self._bytes)

    def revoke(self):
        with self._lock:
            self._revoked = True

    @contextmanager
    def effect_scope(self):
        """Order one callback-free native submission against revoke.

        Already submitted overlapped I/O still belongs to native cleanup. This
        scope never turns a cancelled/unknown completion into unsubmitted work.
        """
        with self._lock:
            yield self.admitted()

    def admitted(self):
        try:
            with self._lock:
                mode = self.config.mode  # Validation may take time; do it before the final clock.
                now = self._clock()
                return (not self._revoked and type(now) in (int, float) and math.isfinite(now)
                        and self._issued <= now < self._expires and mode == 'guarded-fake')
        except Exception:
            return False

    def matches(self, command, cwd, environment):
        if not self.admitted():
            return False
        python, args, expected_cwd, env = _target()
        return (tuple(command) == (str(python), *args) and Path(cwd) == expected_cwd
                and environment == env and self.admitted())

    def admits_reference(self, reference, *, no_ref=False):
        # Synthetic assets have their own scope; runtime trust cannot authorize
        # any model or real reference. The guarded child independently rejects
        # all reads outside its fixture area and all external effects.
        if not self.admitted() or no_ref:
            return False
        try:
            from app.smoke.paths import normalized_absolute, check_path
            path = normalized_absolute(reference)
            if not path.is_relative_to(self.config.root):
                return False
            check_path(path)
            return path.is_file()
        except Exception:
            return False

    def tts_options(self):
        config = self.config
        python, args, cwd, env = _target()
        return dict(tts_root=cwd, python_executable=python, worker_arguments=list(args),
            worker_cwd=cwd, worker_environment=dict(env), native_transport=True,
            local_worker_launch=self, output_dir=config.root/'wav',
            fake_worker_launch=None, real_worker_launch=None,
            start_timeout_ms=10000, generation_timeout_ms=config.operation_timeout_ms,
            preload_timeout_ms=config.operation_timeout_ms, shutdown_timeout_ms=2000)


def bind_local_dependencies(*args, **kwargs):
    """Same mandatory local-tokenizer/watermark contract, synthetic modules only.

    This is an assembly seam for Offline checks, not a real import/entry API.
    """
    from app.smoke.tts_real_entry import bind_dependencies
    return bind_dependencies(*args, **kwargs)
