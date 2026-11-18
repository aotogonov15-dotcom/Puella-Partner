"""S27専用の末尾計測。音声を保存せず、固定窓の集計値だけを返す。"""
from hashlib import sha256
import math
import os
from pathlib import Path
import stat
import struct
import wave

from app.normal.irodori_launch import absolute_path
from app.services.trial_wav import inspect_wave


WINDOWS_MS = (50, 100, 200)
QUIET_THRESHOLD_DBFS = -60
_QUIET_AMPLITUDE = 10 ** (QUIET_THRESHOLD_DBFS / 20)
_MAX_WAV_BYTES = 8 * 1024 * 1024  # 通常音声経路と同じ上限


def _window_frames(frames, sample_rate, duration_ms):
    return min(frames, sample_rate * duration_ms // 1000)


def _dbfs(magnitude):
    if not math.isfinite(magnitude):
        raise ValueError("s27_tail_samples_refused")
    return 20 * math.log10(magnitude) if magnitude > 0 else None


def _measure_tail(tail, frames, sample_rate):
    windows = {}
    for duration_ms in WINDOWS_MS:
        count = _window_frames(frames, sample_rate, duration_ms)
        samples = tail[-count:]
        peak = max(map(abs, samples))
        # Peak scaling keeps the mean square finite even for very small samples.
        rms_dbfs = None
        if peak:
            rms_dbfs = _dbfs(peak) + 10 * math.log10(
                math.fsum((sample / peak) ** 2 for sample in samples) / count)
        quiet_frames = 0
        for sample in reversed(samples):
            if abs(sample) > _QUIET_AMPLITUDE:
                break
            quiet_frames += 1
        windows[str(duration_ms)] = {
            "frames": count,
            "peak_dbfs": _dbfs(peak),
            "rms_dbfs": rms_dbfs,
            "last_sample_abs": abs(samples[-1]),
            "last_sample_jump_dbfs": _dbfs(abs(samples[-1] - samples[-2])) if count >= 2 else None,
            "trailing_quiet_frames": quiet_frames,
        }
    return {"frames": frames, "sample_rate": sample_rate, "windows": windows}


def measure_tensor(audio, sample_rate):
    """CPUのmono (1, frames) から、末尾200 ms以内だけをPython数値に変換する。

    full scaleは1.0。最後の隣接サンプル間の絶対差をjumpとして測る。
    0振幅と1 frameのjumpはNone。quietは絶対値0.001以下の末尾連続frame数。
    """
    if type(sample_rate) is not int or not 8000 <= sample_rate <= 192000:
        raise ValueError("s27_tail_rate_refused")
    shape = tuple(getattr(audio, "shape", ()))
    if (len(shape) != 2 or shape[0] != 1
            or type(shape[1]) is not int or shape[1] <= 0
            or getattr(getattr(audio, "device", None), "type", "cpu") != "cpu"):
        raise ValueError("s27_tail_tensor_refused")
    frames = shape[1]
    tail_frames = _window_frames(frames, sample_rate, WINDOWS_MS[-1])
    tail = audio.detach()[0, frames - tail_frames:].tolist()
    if (len(tail) != tail_frames
            or any(type(sample) is not float or not math.isfinite(sample) for sample in tail)):
        raise ValueError("s27_tail_samples_refused")
    return _measure_tail(tail, frames, sample_rate)


def _wav_identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not 44 <= info.st_size <= _MAX_WAV_BYTES):
        raise ValueError("s27_tail_wav_refused")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _safe_wav_path(path):
    path = Path(absolute_path(os.fspath(path)))
    for ancestor in reversed(path.parents):
        info = ancestor.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("s27_tail_path_refused")
    return path


def measure_wav(path):
    """既に保存されたmono PCM16を読み、集計値・SHA256・byte数を返す。"""
    path = _safe_wav_path(path)
    before = path.lstat()
    identity = _wav_identity(before)
    file_bytes = before.st_size
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    with open(os.open(path, flags), "rb") as source:
        if _wav_identity(os.fstat(source.fileno())) != identity:
            raise ValueError("s27_tail_wav_changed")

        def read_at(offset, size):
            source.seek(offset)
            value = source.read(size)
            if len(value) != size:
                raise ValueError("s27_tail_wav_short")
            return value

        facts = inspect_wave(read_at, file_bytes)
        if (facts["encoding"], facts["channels"], facts["bits"]) != ("PCM", 1, 16):
            raise ValueError("s27_tail_format_refused")
        frames, sample_rate = facts["frames"], facts["sample_rate"]
        tail_frames = _window_frames(frames, sample_rate, WINDOWS_MS[-1])
        source.seek(0)
        with wave.open(source, "rb") as wav:
            wav.setpos(frames - tail_frames)
            pcm = wav.readframes(tail_frames)
        if len(pcm) != tail_frames * 2:
            raise ValueError("s27_tail_wav_short")

        digest = sha256()
        for offset in range(0, file_bytes, 65536):
            digest.update(read_at(offset, min(65536, file_bytes - offset)))
        if (source.read(1) or _wav_identity(os.fstat(source.fileno())) != identity
                or _wav_identity(_safe_wav_path(path).lstat()) != identity):
            raise ValueError("s27_tail_wav_changed")

    tail = [sample / 32768 for sample in struct.unpack(f"<{tail_frames}h", pcm)]
    return _measure_tail(tail, frames, sample_rate), digest.hexdigest(), file_bytes
