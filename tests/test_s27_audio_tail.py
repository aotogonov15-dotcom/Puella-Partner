"""Stage hooks on a fixed Irodori-shaped fake. No Torch or audio device."""
from dataclasses import replace
from pathlib import Path
import struct
from types import SimpleNamespace
import wave

import pytest

from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11.audio_tail import TailDiagnostic, verify_tail_evidence
from app.s11.gate import TailDiagnosticPlan, TrialSession
from app.s11.operator import SafeSink


class Audio:
    def __init__(self, samples):
        self.samples = samples
        self.shape = (1, len(samples))

    def detach(self):
        return self

    def __getitem__(self, key):
        row, window = key
        selected = self.samples[window]
        if row == 0:
            return SimpleNamespace(tolist=lambda: selected)
        assert row == slice(None)
        return Audio(selected)


@pytest.fixture
def session(tmp_path):
    root = tmp_path / "trial"
    spec = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(root / "runtime"))
    plan = TailDiagnosticPlan(spec, str(root), (), dict(name="fake", uuid="fake", pci_bus_id="fake"))
    session = TrialSession(plan)
    session.initialize()
    session.create_layout()
    return session


def fake_modules(output, effect):
    events = []

    def flattening(latent, **options):
        events.append("original_trim")
        assert latent == "synthetic_latent"
        return 25

    class Watermarker:
        def encode_batch(self, audios, *, sample_rate):
            assert not output.exists()
            events.append("checked_encode")
            assert sample_rate == 48000 and audios[0].shape == (1, 6000)
            if effect == "encode_failed":
                raise RuntimeError("existing_encode_refusal")
            samples = [0.375] * (5999 if effect == "short_encode" else 6000)
            return [Audio(samples)]

    class Runtime:
        codec = SimpleNamespace(sample_rate=48000)

        def synthesize(self, req):
            decode_mode, num_candidates, i = "sequential", 1, 0
            pred_frames, latent_steps, hop_length = 30.2, 30, 240
            target_samples = latent_steps * hop_length
            audio_i = Audio([0.25] * 6000 + [0.5] * 3000)
            point = runtime.find_flattening_point("synthetic_latent") if effect != "skip_trim_hook" else 25
            max_samples = min(target_samples, point * hop_length)
            return Watermarker().encode_batch([audio_i[:, :max_samples]], sample_rate=self.codec.sample_rate)[0]

    def save(path, audio, sample_rate):
        events.append("original_save")
        frames = [int(value * 32768) for value in audio.samples]
        if effect == "short_wav":
            frames.pop()
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
            stream.writeframes(struct.pack(f"<{len(frames)}h", *frames))
        return path

    runtime = SimpleNamespace(InferenceRuntime=Runtime, find_flattening_point=flattening, save_wav=save)
    engine = SimpleNamespace(save_wav=save)
    watermark = SimpleNamespace(SilentCipherWatermarker=Watermarker)
    return runtime, engine, watermark, events


def test_fixed_four_stages_are_numeric_and_match_safe_sink(session):
    output = Path(session.plan.launch.output_root) / "one.wav"
    runtime, engine, watermark, events = fake_modules(output, None)
    tail = TailDiagnostic(session)
    tail.generation_path(str(output))
    with tail.bind(runtime, engine, watermark):
        assert not output.exists()
        audio = runtime.InferenceRuntime().synthesize(SimpleNamespace(trim_tail=True, seconds=None))
        engine.save_wav(output, audio, 48000)
    assert events == ["original_trim", "checked_encode", "original_save"]
    sink = SafeSink(session.plan.launch.output_root)
    assert sink.play(output, playback_id="fixed", start_authorized=lambda: True)
    [receipt] = sink.receipts
    record = verify_tail_evidence(session.plan, receipt)
    assert record["trim"]["flattening_latent_frame"] == 25
    assert record["trim"]["target_samples"] == 7200
    stages = record["stages"]
    assert [stages[name]["frames"] for name in ("decoded", "trimmed", "watermarked", "wav")] == [
        9000, 6000, 6000, 6000]
    assert [stages["wav"]["windows"][key]["frames"] for key in ("50", "100", "200")] == [2400, 4800, 6000]
    assert stages["decoded"]["windows"]["50"]["last_sample_abs"] == 0.5
    assert stages["trimmed"]["windows"]["50"]["last_sample_abs"] == 0.25
    assert stages["watermarked"]["windows"] == stages["wav"]["windows"]
    assert set(record) == {"schema", "plan", "trim", "stages", "windows_ms", "quiet_threshold_dbfs", "wav"}
    assert list(output.parent.glob("*.wav")) == [output]
    with pytest.raises(TtsWorkerError, match="s27_audio_tail_unconfirmed"):
        verify_tail_evidence(session.plan, dict(receipt, sha256="a" * 64))
    with pytest.raises(TtsWorkerError, match="s27_audio_tail_unconfirmed"):
        tail.generation_path(output.with_name("second.wav"))


@pytest.mark.parametrize("failure,written", [
    ("skip_trim_hook", False), ("encode_failed", False), ("short_encode", False), ("short_wav", True),
])
def test_fault_restores_all_hooks_and_cannot_publish_success(session, failure, written):
    output = Path(session.plan.launch.output_root) / "one.wav"
    runtime, engine, watermark, events = fake_modules(output, failure)
    originals = runtime.find_flattening_point, engine.save_wav, watermark.SilentCipherWatermarker.encode_batch
    tail = TailDiagnostic(session)
    tail.generation_path(output)
    with pytest.raises((TtsWorkerError, RuntimeError)):
        with tail.bind(runtime, engine, watermark):
            audio = runtime.InferenceRuntime().synthesize(SimpleNamespace(trim_tail=True, seconds=None))
            engine.save_wav(output, audio, 48000)
    assert (runtime.find_flattening_point, engine.save_wav, watermark.SilentCipherWatermarker.encode_batch) == originals
    assert output.exists() is written
    assert ("original_save" in events) is written
    assert not list((Path(session.plan.root) / "evidence").glob("audio-tail.*"))


def test_a_trim_call_from_another_code_path_does_not_invoke_original(session):
    output = Path(session.plan.launch.output_root) / "one.wav"
    runtime, engine, watermark, events = fake_modules(output, None)
    tail = TailDiagnostic(session)
    tail.generation_path(output)
    with tail.bind(runtime, engine, watermark), pytest.raises(TtsWorkerError, match="s27_audio_tail_unconfirmed"):
        runtime.find_flattening_point("synthetic_latent")
    assert not events
