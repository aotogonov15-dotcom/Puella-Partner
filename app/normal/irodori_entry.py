"""閉鎖中の通常Irodori bootstrap候補。importはstdlibのみ、実mainは常時CLOSED。

assemble_bootstrap/assemble_entryは注入依存で同じ構成をオフライン検証する。
通信をOSで遮断するsandboxではない。既存trialのissuer/sourceは変更しない。
"""
from contextlib import contextmanager, ExitStack, nullcontext
from contextvars import ContextVar
import importlib
import math
import os
from pathlib import Path
import sys


class EntryClosed(RuntimeError):
    pass


def _closed():
    raise EntryClosed("real_tts_closed")


def read_bootstrap(stream):
    from app.normal.irodori_launch import LaunchSpec, MAX_BOOTSTRAP_BYTES
    raw = stream.readline(MAX_BOOTSTRAP_BYTES + 1)
    return LaunchSpec.from_bootstrap_frame(raw)


def assemble_bootstrap(input_stream, *, bindings=None):
    if bindings is None:
        _closed()
    spec = read_bootstrap(input_stream)
    assemble_entry(spec, bindings=bindings)
    return spec


@contextmanager
def _local_only_hub(importer):
    hub = importer("huggingface_hub")
    before = {}
    def denied(*args, **kwargs):
        raise RuntimeError("irodori_download_refused")
    try:
        for name in ("hf_hub_download", "snapshot_download"):
            before[name] = getattr(hub, name)
            setattr(hub, name, denied)
        yield
    finally:
        for name, original in before.items():
            setattr(hub, name, original)


def _audio_snapshot(audio, *, error):
    """独立したfloat32波形でskip条件を検査する。復号品質の保証ではない。"""
    try:
        shape = tuple(audio.shape)
        if len(shape) not in (1, 2) or (len(shape) == 2 and shape[0] != 1):
            raise ValueError("audio shape")
        vector = audio.detach().float().cpu().reshape(-1).clone()
        if vector.numel() == 0 or not vector.isfinite().all().item():
            raise ValueError("empty or nonfinite audio")
        power = float(vector.square().mean().item())
        if not math.isfinite(power) or power <= 0:
            raise ValueError("nonpositive or nonfinite power")
        return shape, vector
    except Exception:
        raise RuntimeError(error) from None


def _same_samples(left, right):
    return left.numel() == right.numel() and not (left != right).any().item()


class _WatermarkCompletions:
    """1 synthesize内のencode完了を、その返却波形にだけ結び付ける。"""
    def __init__(self):
        self._active = ContextVar("irodori_watermark_completion", default=None)

    def started(self, watermarker):
        active = self._active.get()
        if active is not None:
            active["attempts"] += 1
            active["receipt"] = None
            if active["watermarker"] is not watermarker or active["attempts"] != 1:
                raise RuntimeError("irodori_watermark_incomplete")
        return active

    @staticmethod
    def completed(active, audios, snapshots, sample_rate):
        if active is not None:
            active["receipt"] = (tuple(audios), snapshots, sample_rate)

    def synthesize(self, runtime, *args, **kwargs):
        watermarker = getattr(runtime, "watermarker", None)
        if watermarker is None or getattr(watermarker, "ready", False) is not True:
            raise RuntimeError("irodori_watermark_unavailable")
        if self._active.get() is not None:
            raise RuntimeError("irodori_watermark_incomplete")
        active = dict(watermarker=watermarker, attempts=0, receipt=None)
        token = self._active.set(active)
        try:
            result = runtime.synthesize(*args, **kwargs)
            receipt = active["receipt"]
            if receipt is None or active["attempts"] != 1:
                raise RuntimeError("irodori_watermark_incomplete")
            audios, snapshots, sample_rate = receipt
            returned = getattr(result, "audios", None)
            returned_rate = getattr(result, "sample_rate", None)
            if (runtime.watermarker is not watermarker or type(returned) is not list
                    or len(returned) != len(audios)
                    or any(actual is not encoded for actual, encoded in zip(returned, audios))
                    or getattr(result, "audio", None) is not audios[0]
                    or type(returned_rate) is not int or returned_rate != sample_rate):
                raise RuntimeError("irodori_watermark_incomplete")
            for audio, (shape, snapshot) in zip(result.audios, snapshots):
                current_shape, current = _audio_snapshot(audio, error="irodori_watermark_incomplete")
                if current_shape != shape or not _same_samples(current, snapshot):
                    raise RuntimeError("irodori_watermark_incomplete")
            return result
        finally:
            active.clear()
            self._active.reset(token)


class _WatermarkedRuntime:
    """既存runtimeへの委譲を保ち、保存前の共通synthesize境界だけを検査する。"""
    def __init__(self, runtime, completions):
        self._runtime, self._completions = runtime, completions

    def __getattr__(self, name):
        return getattr(self._runtime, name)

    def synthesize(self, *args, **kwargs):
        return self._completions.synthesize(self._runtime, *args, **kwargs)


@contextmanager
def bind_local_dependencies(spec, tokenizer, watermark, *, importer, require_file):
    """Explicit local tokenizer/codec/watermark, no remote or silent fallback."""
    wrapper, watermarker = tokenizer.PretrainedTextTokenizer, watermark.SilentCipherWatermarker
    original_tokenizer = wrapper.__dict__["from_pretrained"]
    original_load = watermarker.__dict__["_load_backend"]
    original_encode = watermarker.__dict__["encode_batch"]
    completions = _WatermarkCompletions()
    mapping = {spec.tokenizer_repo: spec.tokenizer}
    if spec.caption_tokenizer is not None:
        mapping[spec.caption_tokenizer_repo] = spec.caption_tokenizer

    def local_tokenizer(cls, repo_id, add_bos=True, local_files_only=False):
        if repo_id not in mapping or type(add_bos) is not bool:
            raise RuntimeError("irodori_tokenizer_refused")
        snapshot = Path(mapping[repo_id])
        for name in ("tokenizer.json", "tokenizer_config.json"):
            require_file(str(snapshot / name))
        loaded = importer("transformers").PreTrainedTokenizerFast.from_pretrained(
            str(snapshot), local_files_only=True, trust_remote_code=False, token=False)
        if loaded.is_fast is not True:
            raise RuntimeError("irodori_tokenizer_refused")
        return cls(tokenizer=loaded, add_bos=add_bos)

    def local_watermark(*, device, model_type):
        if model_type != "44.1k":
            raise RuntimeError("irodori_watermark_refused")
        root = Path(spec.silentcipher_root)
        for name in ("hparams.yaml", "enc_c.ckpt", "dec_c.ckpt", "dec_m_0.ckpt"):
            require_file(str(root / name))
        # get_model's default CWD-relative layout is never used. Hub functions
        # are denied for the full assembly if a dependency attempts fallback.
        result = importer("silentcipher").get_model(model_type=model_type, device=device,
            ckpt_path=str(root), config_path=str(root / "hparams.yaml"))
        if result is None:
            raise RuntimeError("irodori_watermark_unavailable")
        return result

    def checked_encode(self, audios, *, sample_rate):
        active = completions.started(self)
        if (self.ready is not True or type(audios) is not list or not audios
                or type(sample_rate) is not int or sample_rate <= 0):
            raise RuntimeError("irodori_watermark_unavailable")
        before = [_audio_snapshot(audio, error="irodori_watermark_unavailable") for audio in audios]
        result = original_encode(self, audios, sample_rate=sample_rate)
        if type(result) is not list or len(result) != len(before):
            raise RuntimeError("irodori_watermark_incomplete")
        after = [_audio_snapshot(audio, error="irodori_watermark_incomplete") for audio in result]
        if any(shape != old_shape or _same_samples(audio, old_audio)
                for (shape, audio), (old_shape, old_audio) in zip(after, before)):
            raise RuntimeError("irodori_watermark_incomplete")
        completions.completed(active, result, after, sample_rate)
        return result

    try:
        wrapper.from_pretrained = classmethod(local_tokenizer)
        watermarker._load_backend = staticmethod(local_watermark)
        watermarker.encode_batch = checked_encode
        yield completions
    finally:
        wrapper.from_pretrained = original_tokenizer
        watermarker._load_backend = original_load
        watermarker.encode_batch = original_encode


def configured_engine_factory(spec, voice_engine, runtime, *, require_file, watermark_completions):
    """Reuse upstream generation/claim/close, replace only fixed-Hub load."""
    class ConfiguredEngine(voice_engine.VoiceEngine):
        def load(self):
            if self._runtime is not None:
                return
            require_file(spec.checkpoint)
            require_file(spec.codec)
            key = runtime.RuntimeKey(checkpoint=spec.checkpoint,
                model_device=spec.model_device, model_precision=spec.model_precision,
                codec_repo=spec.codec, codec_device=spec.codec_device,
                codec_precision=spec.codec_precision, codec_deterministic_encode=True,
                codec_deterministic_decode=True, compile_model=False, compile_dynamic=False)
            self._runtime = _WatermarkedRuntime(
                runtime.InferenceRuntime.from_key(key), watermark_completions)
    return ConfiguredEngine


def assemble_entry(spec, *, bindings=None, close_observer=None):
    """No production binding is selected implicitly. Fake importers use this path."""
    if bindings is None:
        _closed()
    from app.normal.irodori_launch import LaunchSpec
    if type(spec) is not LaunchSpec:
        raise ValueError("irodori_launch_refused")
    observation_failed = False
    def observe(phase):
        nonlocal observation_failed
        if close_observer is not None:
            try:
                close_observer(phase)
            except BaseException:
                # Diagnostics cannot interrupt the existing scope cleanup. A
                # later real worker/scope failure keeps its original exception.
                observation_failed = True
    with bindings.runtime_scope(spec):
        # Apply deny-download before importing the upstream modules that capture
        # these functions. This is a dependency guard, not an OS network fence.
        with _local_only_hub(bindings.import_module):
            tokenizer = bindings.import_module("irodori_tts.tokenizer")
            watermark = bindings.import_module("irodori_tts.watermark")
            with bind_local_dependencies(spec, tokenizer, watermark,
                    importer=bindings.import_module, require_file=bindings.require_file) as completions:
                engine = bindings.import_module("irodori_tts.voice_engine")
                runtime = bindings.import_module("irodori_tts.inference_runtime")
                worker = bindings.import_module("irodori_tts.local_worker")
                tail = getattr(bindings, "tail_observer", None)
                observation = nullcontext() if tail is None else tail.bind(runtime, engine, watermark)
                with observation:
                    factory = configured_engine_factory(spec, engine, runtime,
                        require_file=bindings.require_file, watermark_completions=completions)
                    worker._configure_standard_streams(*bindings.streams)
                    worker.run_worker(*bindings.streams, engine_factory=factory)
                    observe("worker_returned")
            observe("dependencies_released")
    observe("runtime_released")
    if observation_failed:
        # S11 surfaces this as a nonzero child exit after all scopes return.
        # These markers never stand in for the parent's exact Native return.
        raise RuntimeError("irodori_close_evidence_failed")


def _matches_environment(environ, expected):
    # Windows canonicalizes variable names to uppercase. Reject unexpected
    # names before reading any value, including a credential from a bad launch.
    keys = tuple(environ)
    if len(keys) != len(expected) or any(type(key) is not str for key in keys):
        return False
    normalized = {key.upper(): value for key, value in expected.items()}
    if len(normalized) != len(expected) or {key.upper() for key in keys} != set(normalized):
        return False
    return all(environ[key] == normalized[key.upper()] for key in keys)


class _LocalRuntimeBindings:
    """Unreachable from real main; candidate native-child setup, no parent changes.

    Calling this code requires a later reviewed source change to the CLOSED
    launcher. Current tests inject synthetic modules and filesystem callbacks.
    """
    def __init__(self, streams):
        self.streams = streams

    @staticmethod
    def import_module(name):
        return importlib.import_module(name)

    @staticmethod
    def require_file(value):
        if not Path(value).is_file():
            raise RuntimeError("irodori_local_asset_unavailable")

    def _expected_environment(self, spec):
        return spec.environment

    @contextmanager
    def runtime_scope(self, spec):
        if (tuple(sys.argv[1:]) or not sys.flags.isolated or not sys.flags.no_site
                or not sys.dont_write_bytecode or Path.cwd() != Path(spec.cwd)
                or Path(sys.executable) != Path(spec.interpreter)
                or not _matches_environment(os.environ, self._expected_environment(spec))):
            raise RuntimeError("irodori_process_context_refused")
        before = sys.path[:]
        try:
            with ExitStack() as stack:
                for root in spec.dll_directories:
                    stack.enter_context(os.add_dll_directory(root))
                # No addsitedir: .pth hooks are not part of this startup recipe.
                sys.path[:0] = [spec.source_root, spec.site_packages]
                yield
        finally:
            sys.path[:] = before


def require_entry_launch():
    # No flag, environment setting, bootstrap JSON or factory parameter can
    # open the real executable entry in S10.
    raise SystemExit("real_tts_closed")


def main():
    require_entry_launch()
    # -I -S removes the script/repo path and ambient PYTHONPATH. Only this
    # first-party repository is added before importing the immutable decoder.
    sys.path.insert(0, str(Path(__file__).absolute().parents[2]))
    bindings = _LocalRuntimeBindings((sys.stdin, sys.stdout, sys.stderr))
    return assemble_bootstrap(sys.stdin.buffer, bindings=bindings)


if __name__ == "__main__":
    main()
