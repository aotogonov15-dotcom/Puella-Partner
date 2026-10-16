"""Stage B の固定公開snapshot。stdlibのみ、download/既存cache修復なし。"""

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import shutil

from app.smoke.paths import IsolationError, SmokePaths, check_path, normalized_absolute


@dataclass(frozen=True)
class Asset:
    role: str
    repo: str
    revision: str
    filename: str
    size: int
    sha256: str

    @property
    def relative(self):
        return Path("models--" + self.repo.replace("/", "--")) / "snapshots" / self.revision / self.filename


PUBLIC_ASSETS = (
    Asset("base", "Aratako/Irodori-TTS-500M-v3", "236c1e56591279fc24e3c1bf6609fc06e48dde28",
          "model.safetensors", 2048269748, "c4b8e7e982697664f829b7fb6bea307a25bd7ee013ad0d6114efc3e326acbd54"),
    Asset("codec", "Aratako/Semantic-DACVAE-Japanese-32dim", "47376ee24834d7a05a48ebabfe3cde29b3c5e214",
          "weights.pth", 429620065, "db120339c5ee7eca1912cdf29bc612b947a0808e69c3cebfb4936b45a762c1d5"),
    Asset("tokenizer", "llm-jp/llm-jp-3-150m", "b112feef602fff752e4dac4c30af6a2c2fa41c7a",
          "config.json", 680, "d5eb2e6c59d644bc077e08111359cc15ed21669e7bba8f48f3cfa4450fff7b0c"),
    Asset("tokenizer", "llm-jp/llm-jp-3-150m", "b112feef602fff752e4dac4c30af6a2c2fa41c7a",
          "tokenizer.json", 6416433, "955dc1fa623fab38cc92a3f4ee172423ae6d73201c4207569bfdf5626bc733f0"),
    Asset("tokenizer", "llm-jp/llm-jp-3-150m", "b112feef602fff752e4dac4c30af6a2c2fa41c7a",
          "tokenizer_config.json", 494, "1b457c73c2b6b683cbea24d883f7e5fa56fdd70b7cbf2fc8f42c0fd8de54c7a9"),
    Asset("tokenizer", "llm-jp/llm-jp-3-150m", "b112feef602fff752e4dac4c30af6a2c2fa41c7a",
          "special_tokens_map.json", 237, "f60631bdd138eb0c7db3d306fcf5e475a22d808fa2e2b2ad98cc32d17281194b"),
)
MARKER = ".stage-b-assets-v1.json"


def fixture_bytes(asset):
    return ("puella-stage-b-synthetic-v1:" + asset.filename).encode("ascii")


def catalogue(synthetic=False):
    if type(synthetic) is not bool:
        raise IsolationError("explicit asset set required")
    if not synthetic:
        return PUBLIC_ASSETS
    return tuple(replace(a, size=len(fixture_bytes(a)),
                         sha256=hashlib.sha256(fixture_bytes(a)).hexdigest()) for a in PUBLIC_ASSETS)


def digest(path):
    check_path(path)
    with path.open("rb") as file:
        value = hashlib.sha256()
        for block in iter(lambda: file.read(4 * 1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def check_file(path, size, sha256):
    check_path(path)
    if not path.is_file() or path.stat().st_size != size or digest(path) != sha256:
        raise IsolationError("pinned file missing or corrupt")


def hub(paths):
    return paths.inside(paths.cache / "hf" / "hub")


def manifest(synthetic=False):
    return dict(format="puella-stage-b-assets-v1", synthetic=synthetic,
                watermark="disabled", assets=[asdict(a) for a in catalogue(synthetic)])


def _expected_files(paths, synthetic):
    files = {hub(paths) / a.relative for a in catalogue(synthetic)}
    files.update(hub(paths) / a.relative.parts[0] / "refs" / "main" for a in catalogue(synthetic))
    return files


def validate_assets(paths, *, synthetic=False):
    paths.validate()
    value = json.loads(paths.inside(paths.root / MARKER).read_text(encoding="utf-8"))
    if value != manifest(synthetic):
        raise IsolationError("unrecognized asset manifest")
    expected = _expected_files(paths, synthetic)
    actual = {p for p in hub(paths).rglob("*") if p.is_file()}
    # Unknown folders (even an empty Sony cache) must not be adopted.
    directories = {parent for file in expected for parent in file.parents if parent.is_relative_to(hub(paths))}
    if actual != expected or any(p.is_dir() and p not in directories for p in hub(paths).rglob("*")):
        raise IsolationError("unexpected offline cache entry")
    for asset in catalogue(synthetic):
        check_file(hub(paths) / asset.relative, asset.size, asset.sha256)
        ref = hub(paths) / asset.relative.parts[0] / "refs" / "main"
        if ref.read_bytes() != asset.revision.encode("ascii"):
            raise IsolationError("offline revision mismatch")
    return {role: tuple(hub(paths) / a.relative for a in catalogue(synthetic) if a.role == role)
            for role in ("base", "tokenizer", "codec")}


def _short_enough(path):
    if os.name == "nt" and len(str(path)) >= 250:
        raise IsolationError("use a shorter dedicated root")


def prepare_assets(paths, source_cache, *, synthetic=False):
    """全source検証後に実体copy、markerを最後に公開。不完全treeは再採用しない。"""
    paths.validate()
    marker = paths.inside(paths.root / MARKER)
    if marker.exists():
        return validate_assets(paths, synthetic=synthetic)
    destination = hub(paths)
    if destination.exists() and any(destination.iterdir()):
        raise IsolationError("partial or foreign cache; no repair")
    source = normalized_absolute(source_cache)
    if source == paths.root or source.is_relative_to(paths.root) or paths.root.is_relative_to(source):
        raise IsolationError("source and destination overlap")
    assets = catalogue(synthetic)
    for asset in assets:
        _short_enough(destination / asset.relative)
        check_file(source / asset.relative, asset.size, asset.sha256)
    if shutil.disk_usage(paths.root).free < sum(a.size for a in assets) + 64 * 1024 * 1024:
        raise IsolationError("insufficient copy space")
    # Recheck protected identity and aliases immediately before mutations.
    if SmokePaths(paths.root).root != paths.root:
        raise IsolationError("root identity changed")
    paths.validate()
    for asset in assets:
        target = paths.inside(destination / asset.relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        check_path(source / asset.relative)
        with (source / asset.relative).open("rb") as original, target.open("xb") as copy:
            shutil.copyfileobj(original, copy, 4 * 1024 * 1024)
            copy.flush()
            os.fsync(copy.fileno())
        check_file(target, asset.size, asset.sha256)
        check_file(source / asset.relative, asset.size, asset.sha256)
    for asset in {a.repo: a for a in assets}.values():
        ref = paths.inside(destination / asset.relative.parts[0] / "refs" / "main")
        ref.parent.mkdir(parents=True)
        with ref.open("xb") as file:
            file.write(asset.revision.encode("ascii"))
            file.flush()
            os.fsync(file.fileno())
    with marker.open("x", encoding="utf-8") as file:
        json.dump(manifest(synthetic), file, sort_keys=True)
        file.flush()
        os.fsync(file.fileno())
    return validate_assets(paths, synthetic=synthetic)
