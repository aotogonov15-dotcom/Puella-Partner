"""固定窓の計測と保存済みPCM16の検査を合成波形で確認する。"""
from hashlib import sha256
import math
import os
import struct
from types import SimpleNamespace
import wave

import pytest

from app.s11.audio_tail_metrics import measure_tensor, measure_wav


class _Tensor:
    def __init__(self, samples, *, first_allowed=0):
        self.shape = (1, len(samples))
        self.samples = samples
        self.first_allowed = first_allowed
        self.detached = False

    def detach(self):
        self.detached = True
        return self

    def __getitem__(self, index):
        assert self.detached
        channel, window = index
        assert channel == 0 and window.start >= self.first_allowed
        return SimpleNamespace(tolist=lambda: self.samples[window])


def _dbfs(amplitude):
    return 20 * math.log10(amplitude)


def test_tensor_measures_only_the_fixed_tail_windows():
    rate = 8000
    audio = _Tensor(
        [2.0] * 500 + [0.75] * 800 + [0.5] * 400 + [0.25] * 398 + [0.001, -0.0005],
        first_allowed=500,
    )
    metrics = measure_tensor(audio, rate)
    assert metrics["frames"] == 2100 and metrics["sample_rate"] == rate
    assert set(metrics["windows"]) == {"50", "100", "200"}
    last_50_energy = 398 * 0.25 ** 2 + 0.001 ** 2 + 0.0005 ** 2
    last_100_energy = last_50_energy + 400 * 0.5 ** 2
    cases = (
        ("50", 400, 0.25, last_50_energy),
        ("100", 800, 0.5, last_100_energy),
        ("200", 1600, 0.75, last_100_energy + 800 * 0.75 ** 2),
    )
    for duration, frames, peak, energy in cases:
        assert metrics["windows"][duration] == {
            "frames": frames,
            "peak_dbfs": pytest.approx(_dbfs(peak)),
            "rms_dbfs": pytest.approx(_dbfs(math.sqrt(energy / frames))),
            "last_sample_abs": 0.0005,
            "last_sample_jump_dbfs": pytest.approx(_dbfs(0.0015)),
            "trailing_quiet_frames": 2,
        }


def test_silence_and_short_windows_have_no_fabricated_frames_or_levels():
    metrics = measure_tensor(_Tensor([0.0] * 500), 8000)
    for duration, count in (("50", 400), ("100", 500), ("200", 500)):
        assert metrics["windows"][duration] == {
            "frames": count,
            "peak_dbfs": None,
            "rms_dbfs": None,
            "last_sample_abs": 0.0,
            "last_sample_jump_dbfs": None,
            "trailing_quiet_frames": count,
        }
    single = measure_tensor(_Tensor([-0.5]), 48000)["windows"]["200"]
    assert single["frames"] == 1
    assert single["peak_dbfs"] == single["rms_dbfs"] == pytest.approx(_dbfs(0.5))
    assert single["last_sample_abs"] == 0.5
    assert single["last_sample_jump_dbfs"] is None
    assert single["trailing_quiet_frames"] == 0


@pytest.mark.parametrize("audio, rate", [
    (_Tensor([]), 48000),
    (_Tensor([float("nan")]), 48000),
    (_Tensor([float("inf")]), 48000),
    (_Tensor([0.0]), 0),
    (SimpleNamespace(shape=(2, 12000)), 48000),
    (SimpleNamespace(shape=(1, 12000), device=SimpleNamespace(type="cuda")), 48000),
])
def test_tensor_invalid_inputs_are_refused(audio, rate):
    with pytest.raises(ValueError):
        measure_tensor(audio, rate)


def _write_wav(path, frames, *, channels=1, width=2, rate=48000):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(frames)


def test_saved_pcm16_reads_only_tail_samples_and_hashes_unchanged_file(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.wav"
    samples = [32767] * 28000 + [-32768] * 4800 + [8192] * 4797 + [-8192, 32, 0]
    _write_wav(path, struct.pack(f"<{len(samples)}h", *samples))
    raw = path.read_bytes()
    modified = path.stat().st_mtime_ns
    reads = []
    read_frames = wave.Wave_read.readframes

    def observe_read(wav, count):
        reads.append((wav.tell(), count))
        return read_frames(wav, count)

    monkeypatch.setattr(wave.Wave_read, "readframes", observe_read)

    metrics, checksum, file_bytes = measure_wav(path)

    assert metrics == measure_tensor(_Tensor([sample / 32768 for sample in samples]), 48000)
    assert reads == [(28000, 9600)]
    assert metrics["windows"]["50"]["trailing_quiet_frames"] == 2
    assert checksum == sha256(raw).hexdigest()
    assert file_bytes == len(raw)
    assert path.read_bytes() == raw and path.stat().st_mtime_ns == modified
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("channels, width", [(2, 2), (1, 1), (1, 3)])
def test_saved_wav_must_be_mono_pcm16(tmp_path, channels, width):
    path = tmp_path / "unsupported.wav"
    _write_wav(path, bytes(channels * width * 2), channels=channels, width=width)
    with pytest.raises(ValueError, match="format"):
        measure_wav(path)


def test_saved_wav_rejects_truncation_and_shared_file_identity(tmp_path):
    path = tmp_path / "valid.wav"
    _write_wav(path, b"\0\0" * 2)
    truncated = tmp_path / "truncated.wav"
    truncated.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="RIFF"):
        measure_wav(truncated)

    alias = tmp_path / "alias.wav"
    os.link(path, alias)
    with pytest.raises(ValueError, match="wav_refused"):
        measure_wav(path)
