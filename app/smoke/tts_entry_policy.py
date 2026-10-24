"""Source-gated product profile for the existing supplemental Python guard.

The Stage B diagnostic policy remains unchanged. This is not an OS sandbox;
native syscall containment and real ABI remain separate execution gates.
"""
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class ProductReadPolicy:
    plan_bytes: bytes

    def authorized(self):
        from app.smoke.tts_real_entry import RealTtsLaunch
        return RealTtsLaunch(self.plan_bytes).admitted()

    @property
    def plan(self):
        return json.loads(self.plan_bytes)

    def allows_read(self, path):
        return Path(path) in {Path(p['path']) for p in self.plan['files']}

    def allows_directory(self, path):
        path = Path(path)
        plan = self.plan
        root = Path(plan['root'])
        return (path == root or path.is_relative_to(root)
                or any(path in Path(p['path']).parents for p in plan['files']))

    def allows_write(self, path):
        path = Path(path)
        plan = self.plan
        root = Path(plan['root'])
        immutable = [root / name for name in ('cache/hf/hub', 'Models', 'assets', 'licenses')]
        immutable.extend(Path(p['path']) for p in plan['files'])
        return (path.is_relative_to(root) and path != root
                and not any(path == p or path.is_relative_to(p) or p.is_relative_to(path) for p in immutable))
