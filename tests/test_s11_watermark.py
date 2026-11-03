"""S11 watermark skip regression: synthetic vectors only, no ML runtime."""
from contextlib import contextmanager
import builtins
import math
from types import SimpleNamespace

import pytest

from app.normal import irodori_entry as entry
from app.normal.irodori_launch import synthetic_launch_spec


class Scalar:
    def __init__(self, value):
        self.value = value

    def item(self):
        return self.value


class Vector:
    """Only the tensor operations used by the boundary; ordinary Python numbers."""
    def __init__(self, values, shape=None):
        self.values = tuple(values)
        self.shape = (len(self.values),) if shape is None else shape

    def clone(self):
        return Vector(self.values, self.shape)

    def detach(self):
        return self

    def float(self):
        return self

    def cpu(self):
        return self

    def reshape(self, *_):
        return self

    def numel(self):
        return len(self.values)

    def isfinite(self):
        return Vector(math.isfinite(v) for v in self.values)

    def all(self):
        return Scalar(all(self.values))

    def any(self):
        return Scalar(any(self.values))

    def square(self):
        return Vector(v * v for v in self.values)

    def mean(self):
        return Scalar(sum(self.values) / len(self.values))

    def __ne__(self, other):
        return Vector(a != b for a, b in zip(self.values, other.values))


@pytest.fixture(autouse=True)
def forbid_runtime(monkeypatch):
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name.split('.')[0] in {
            'torch', 'torchaudio', 'transformers', 'silentcipher',
            'irodori_tts', 'huggingface_hub',
        }:
            raise AssertionError("real TTS import prohibited")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)


@contextmanager
def bound(tmp_path, output, *, receipts=False):
    spec = synthetic_launch_spec(output_root=str(tmp_path / 'audio'))
    calls = []
    class Tokenizer:
        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            raise AssertionError("unbound tokenizer")
    class Watermarker:
        ready = True
        @staticmethod
        def _load_backend(**kwargs):
            raise AssertionError("unbound backend")
        def encode_batch(self, audios, **kwargs):
            calls.append(tuple(audios))
            return output(audios)
    original = Watermarker.__dict__['encode_batch']
    with entry.bind_local_dependencies(
            spec, SimpleNamespace(PretrainedTextTokenizer=Tokenizer),
            SimpleNamespace(SilentCipherWatermarker=Watermarker),
            importer=lambda _: pytest.fail("runtime import"),
            require_file=lambda _: pytest.fail("asset read")) as completions:
        instance = Watermarker()
        yield (instance, calls, completions) if receipts else (instance, calls)
    assert Watermarker.__dict__['encode_batch'] is original


@pytest.mark.parametrize('values', [
    [], [0.0, 0.0], [float('nan'), .2], [float('inf'), .2],
    [-float('inf'), .2], [1e-300, 1e-300],
])
def test_invalid_input_rejected_before_encoder(tmp_path, values):
    with bound(tmp_path, lambda xs: xs) as (watermark, calls):
        with pytest.raises(RuntimeError, match='watermark_'):
            watermark.encode_batch([Vector(values)], sample_rate=48000)
        assert calls == []


@pytest.mark.parametrize('output', [
    lambda xs: xs,  # SilentCipher zero-power skip returns original samples.
    lambda xs: [Vector(xs[0].values)],  # Different object, same waveform.
    lambda xs: [Vector([])],
    lambda xs: [Vector([0.0, 0.0])],
    lambda xs: [Vector([float('nan'), .3])],
    lambda xs: [Vector([float('inf'), .3])],
    lambda xs: [Vector([.3])],
    lambda xs: [],
])
def test_skipped_or_incomplete_encoding_is_not_success(tmp_path, output):
    with bound(tmp_path, output) as (watermark, calls):
        with pytest.raises(RuntimeError, match='watermark_'):
            watermark.encode_batch([Vector([.1, .2])], sample_rate=48000)
        assert len(calls) == 1


def test_valid_changed_encoding_returns_same_outputs_and_restores_binding(tmp_path):
    encoded = [Vector([0.0, .21]), Vector([.32, -.11])]
    with bound(tmp_path, lambda xs: encoded) as (watermark, calls):
        result = watermark.encode_batch([Vector([0.0, .2]), Vector([.3, -.1])],
                                        sample_rate=48000)
        assert result is encoded
        assert len(calls) == 1


@pytest.mark.parametrize('ready, audios', [(False, [Vector([.1])]), (True, [])])
def test_unready_or_empty_batch_never_calls_encoder(tmp_path, ready, audios):
    with bound(tmp_path, lambda xs: xs) as (watermark, calls):
        watermark.ready = ready
        with pytest.raises(RuntimeError, match='watermark_'):
            watermark.encode_batch(audios, sample_rate=48000)
        assert calls == []

@pytest.mark.parametrize("shape", [(), (2, 1), (1, 1, 2)])
def test_unsupported_audio_shape_never_calls_encoder(tmp_path, shape):
    with bound(tmp_path, lambda xs: xs) as (watermark, calls):
        with pytest.raises(RuntimeError, match="watermark_unavailable"):
            watermark.encode_batch([Vector([.1, .2], shape)], sample_rate=48000)
        assert calls == []


@pytest.mark.parametrize("sample_rate", [0, -1, True, None, 48000.0])
def test_invalid_sample_rate_never_calls_encoder(tmp_path, sample_rate):
    with bound(tmp_path, lambda xs: xs) as (watermark, calls):
        with pytest.raises(RuntimeError, match="watermark_unavailable"):
            watermark.encode_batch([Vector([.1, .2])], sample_rate=sample_rate)
        assert calls == []


def test_whole_input_batch_is_checked_before_encoding(tmp_path):
    with bound(tmp_path, lambda xs: xs) as (watermark, calls):
        with pytest.raises(RuntimeError, match="watermark_unavailable"):
            watermark.encode_batch([Vector([.1, .2]), Vector([0., 0.])], sample_rate=48000)
        assert calls == []


def test_changed_in_place_encoding_compares_independent_input_snapshot(tmp_path):
    def encode(audios):
        audios[0].values = (.11, .21)
        return audios
    audio = Vector([.1, .2])
    with bound(tmp_path, encode) as (watermark, calls):
        result = watermark.encode_batch([audio], sample_rate=48000)
        assert result[0] is audio and result[0].values == (.11, .21)


def test_input_mutation_cannot_make_original_waveform_look_encoded(tmp_path):
    def encode(audios):
        original = Vector(audios[0].values)
        audios[0].values = (.11, .21)
        return [original]
    with bound(tmp_path, encode) as (watermark, calls):
        with pytest.raises(RuntimeError, match="watermark_incomplete"):
            watermark.encode_batch([Vector([.1, .2])], sample_rate=48000)


@pytest.mark.parametrize("output", [
    lambda xs: None,
    lambda xs: tuple(Vector([.11, .21]) for _ in xs),
    lambda xs: [Vector([.11, .21]), Vector([.31, .41])],
    lambda xs: [Vector([.11, .21], (1, 2))],
    lambda xs: [Vector([1e-300, 1e-300])],
    lambda xs: [Vector([1e300, 1e300])],
])
def test_malformed_or_invalid_output_is_not_encoding_success(tmp_path, output):
    with bound(tmp_path, output) as (watermark, calls):
        with pytest.raises(RuntimeError, match="watermark_incomplete"):
            watermark.encode_batch([Vector([.1, .2])], sample_rate=48000)
        assert len(calls) == 1


def sampling_result(audios, sample_rate=48000):
    return SimpleNamespace(audio=audios[0], audios=audios, sample_rate=sample_rate)


class SyntheticRuntime:
    def __init__(self, watermark, synthesize):
        self.watermarker, self.body = watermark, synthesize
        self.runtime_generation = "synthetic-watermark-runtime"
        self.closed = False

    def synthesize(self, *args, **kwargs):
        return self.body(self, *args, **kwargs)

    def unload(self):
        self.closed = True


def encoded_result(runtime):
    audios = runtime.watermarker.encode_batch([Vector([.1, .2])], sample_rate=48000)
    return sampling_result(audios)


def test_completion_requires_encode_from_this_synthesize_invocation(tmp_path):
    with bound(tmp_path, lambda xs: [Vector([.11, .21])], receipts=True) as (watermark, _, completions):
        runtime = SyntheticRuntime(watermark, lambda runtime: encoded_result(runtime))
        guarded = entry._WatermarkedRuntime(runtime, completions)
        first = guarded.synthesize()
        # A prior success, and a valid encode outside synthesize, cannot satisfy this call.
        outside = watermark.encode_batch([Vector([.1, .2])], sample_rate=48000)
        for stale in (first, sampling_result(outside)):
            runtime.body = lambda runtime, stale=stale: stale
            with pytest.raises(RuntimeError, match="watermark_incomplete"):
                guarded.synthesize()
        runtime.body = lambda runtime: encoded_result(runtime)
        assert guarded.synthesize().audio.values == (.11, .21)
        assert completions._active.get() is None


@pytest.mark.parametrize("fault", [
    "no_encode", "wrong_watermarker", "empty_result", "missing_result", "missing_audios",
    "different_audio", "copied_audios", "wrong_rate", "boolean_rate", "changed_output",
    "double_encode", "swallowed_encode_failure", "swapped_watermarker",
])
def test_synthesis_requires_exact_current_encode_result(tmp_path, fault):
    with bound(tmp_path, lambda xs: [Vector([.11, .21])], receipts=True) as (watermark, _, completions):
        other = type(watermark)()
        def synthesize(runtime):
            if fault == "no_encode":
                result = sampling_result([Vector([.1, .2])])
                result.stage_timings = [("silentcipher_watermark", .1)]
                return result
            if fault == "wrong_watermarker":
                return sampling_result(other.encode_batch([Vector([.1, .2])], sample_rate=48000))
            result = encoded_result(runtime)
            if fault == "empty_result":
                result.audios = []
            elif fault == "missing_result":
                return None
            elif fault == "missing_audios":
                return SimpleNamespace(audio=result.audio, sample_rate=48000)
            elif fault == "different_audio":
                result.audio = Vector(result.audio.values)
            elif fault == "copied_audios":
                result.audios = [Vector(result.audio.values)]
                result.audio = result.audios[0]
            elif fault == "wrong_rate":
                result.sample_rate = 44100
            elif fault == "boolean_rate":
                result.sample_rate = True
            elif fault == "changed_output":
                result.audio.values = (.1, .2)
            elif fault == "double_encode":
                encoded_result(runtime)
            elif fault == "swallowed_encode_failure":
                try:
                    runtime.watermarker.encode_batch([Vector([0., 0.])], sample_rate=48000)
                except RuntimeError:
                    pass
            elif fault == "swapped_watermarker":
                runtime.watermarker = other
            return result
        runtime = SyntheticRuntime(watermark, synthesize)
        with pytest.raises(RuntimeError, match="watermark_"):
            entry._WatermarkedRuntime(runtime, completions).synthesize()
        assert completions._active.get() is None


def test_encoder_failure_never_leaves_receipt_for_following_generation(tmp_path):
    with bound(tmp_path, lambda xs: [Vector([.11, .21])], receipts=True) as (watermark, _, completions):
        prior = []
        def fails_after_encoding(runtime):
            prior.append(encoded_result(runtime))
            raise RuntimeError("synthetic_generation_failure")
        runtime = SyntheticRuntime(watermark, fails_after_encoding)
        guarded = entry._WatermarkedRuntime(runtime, completions)
        with pytest.raises(RuntimeError, match="synthetic_generation_failure"):
            guarded.synthesize()
        runtime.body = lambda runtime: prior[0]
        with pytest.raises(RuntimeError, match="watermark_incomplete"):
            guarded.synthesize()
        assert completions._active.get() is None


def test_unavailable_watermarker_never_enters_synthesis(tmp_path):
    with bound(tmp_path, lambda xs: [Vector([.11, .21])], receipts=True) as (watermark, _, completions):
        watermark.ready = False
        runtime = SyntheticRuntime(watermark, lambda runtime: pytest.fail("synthesis entered"))
        with pytest.raises(RuntimeError, match="watermark_unavailable"):
            entry._WatermarkedRuntime(runtime, completions).synthesize()


@pytest.mark.parametrize("method", ["generate", "generate_with_prepared", "generate_no_ref"])
@pytest.mark.parametrize("encode", [False, True])
def test_configured_factory_all_generation_paths_check_before_save(tmp_path, method, encode):
    with bound(tmp_path, lambda xs: [Vector([.11, .21])], receipts=True) as (watermark, _, completions):
        saves = []
        def synthesize(runtime):
            return encoded_result(runtime) if encode else sampling_result([Vector([.1, .2])])
        runtime = SyntheticRuntime(watermark, synthesize)
        class Engine:
            def __init__(self):
                self._runtime = None
            def generate(self):
                result = self._runtime.synthesize()
                saves.append(result)
                return result
            generate_with_prepared = generate
            generate_no_ref = generate
            def close(self):
                self._runtime.unload()
        runtime_module = SimpleNamespace(RuntimeKey=lambda **kwargs: kwargs,
            InferenceRuntime=SimpleNamespace(from_key=lambda key: runtime))
        factory = entry.configured_engine_factory(
            synthetic_launch_spec(output_root=str(tmp_path / "audio")),
            SimpleNamespace(VoiceEngine=Engine), runtime_module,
            require_file=lambda _: None, watermark_completions=completions)
        engine = factory()
        engine.load()
        assert engine._runtime.runtime_generation == runtime.runtime_generation
        if encode:
            assert getattr(engine, method)() is saves[0]
        else:
            with pytest.raises(RuntimeError, match="watermark_incomplete"):
                getattr(engine, method)()
            assert saves == []
        engine.close()
        assert runtime.closed



def test_every_candidate_must_change_before_batch_is_complete(tmp_path):
    with bound(tmp_path, lambda xs: [Vector([.11, .21]), xs[1]]) as (watermark, calls):
        with pytest.raises(RuntimeError, match="watermark_incomplete"):
            watermark.encode_batch([Vector([.1, .2]), Vector([.3, .4])], sample_rate=48000)
        assert len(calls) == 1


def test_real_encode_exception_cannot_leave_success_receipt(tmp_path):
    fail = [True]
    def encode(audios):
        if fail[0]:
            raise RuntimeError("synthetic_encode_failure")
        return [Vector([.11, .21])]
    with bound(tmp_path, encode, receipts=True) as (watermark, _, completions):
        runtime = SyntheticRuntime(watermark, lambda runtime: encoded_result(runtime))
        guarded = entry._WatermarkedRuntime(runtime, completions)
        with pytest.raises(RuntimeError, match="synthetic_encode_failure"):
            guarded.synthesize()
        assert completions._active.get() is None
        fail[0] = False
        assert guarded.synthesize().audio.values == (.11, .21)


@pytest.mark.parametrize("runtime", [SimpleNamespace(), SimpleNamespace(watermarker=None)])
def test_runtime_without_watermarker_cannot_bypass_check(runtime):
    with pytest.raises(RuntimeError, match="watermark_unavailable"):
        entry._WatermarkedRuntime(runtime, entry._WatermarkCompletions()).synthesize()
