"""Single-worker S27 observation of the pinned Irodori waveform boundaries."""
from contextlib import contextmanager
from hashlib import sha256
import math
import os
from pathlib import Path
import re
from sys import _getframe

from app.normal.tts_worker import TtsWorkerError

from .audio_tail_metrics import WINDOWS_MS, QUIET_THRESHOLD_DBFS, measure_tensor, measure_wav
from .evidence import publish_record, record_bytes
from .gate import decode, is_tail_plan, read_bounded, refused, safe_path
from .quality_gate import SAMPLE_RATE, QualityTailPlan


_SCHEMA = "puella-s27-audio-tail-evidence-v1"
_FAILURE = "s27_audio_tail_unconfirmed"
_STAGES = ("decoded", "trimmed", "watermarked", "wav")


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _trim_sample_limit(trim):
    target = trim["target_samples"]
    flattening = trim["flattening_latent_frame"] * trim["codec_hop_samples"]
    return min(target, flattening) if flattening else target


class TailDiagnostic:
    """Track a single admitted generation without retaining any waveform."""
    def __init__(self, session):
        if not is_tail_plan(session.plan):
            refused(_FAILURE)
        self.session = session
        self._path = None
        self._trim = None
        self._stages = {}
        self._watermarked_identity = None

    def generation_path(self, output_path):
        path = safe_path(output_path)
        if (self._path is not None or path.exists() or path.suffix != ".wav"
                or not path.is_relative_to(Path(self.session.plan.launch.output_root))):
            refused(_FAILURE)
        self._path = path

    def _observe_trim(self, values, point):
        if (self._path is None or self._trim is not None or values["decode_mode"] != "sequential"
                or values["num_candidates"] != 1 or values["i"] != 0
                or values["req"].trim_tail is not True or values["req"].seconds is not None):
            refused(_FAILURE)
        trim = dict(predicted_latent_frames=values["pred_frames"], latent_frames=values["latent_steps"],
                    codec_hop_samples=values["hop_length"], target_samples=values["target_samples"],
                    flattening_latent_frame=point)
        _verify_trim(trim)
        sample_rate = values["self"].codec.sample_rate
        self._stages["decoded"] = measure_tensor(values["audio_i"], sample_rate)
        self._trim = trim

    @contextmanager
    def bind(self, runtime, voice_engine, watermark):
        # The plan pins these exact source files. Observe the direct call site
        # in synthesize, without process tracing or changing Irodori's trim.
        synthesize_code = runtime.InferenceRuntime.synthesize.__code__
        original_trim = runtime.find_flattening_point
        cls = watermark.SilentCipherWatermarker
        checked_encode = cls.__dict__["encode_batch"]
        original_save = voice_engine.save_wav
        if original_save is not runtime.save_wav:
            refused(_FAILURE)

        def observe_flattening(*args, **kwargs):
            caller = _getframe(1)
            if caller.f_code is not synthesize_code:
                refused(_FAILURE)
            point = original_trim(*args, **kwargs)
            self._observe_trim(caller.f_locals, point)
            return point

        def observe_encode(watermarker, audios, *, sample_rate):
            if self._trim is None or "trimmed" in self._stages or type(audios) is not list or len(audios) != 1:
                refused(_FAILURE)
            self._stages["trimmed"] = measure_tensor(audios[0], sample_rate)
            self._verify_trimmed()
            # Never replace the existing exact encode/snapshot validation.
            result = checked_encode(watermarker, audios, sample_rate=sample_rate)
            if type(result) is not list or len(result) != 1:
                refused(_FAILURE)
            self._stages["watermarked"] = measure_tensor(result[0], sample_rate)
            if self._stages["watermarked"]["frames"] != self._stages["trimmed"]["frames"]:
                refused(_FAILURE)
            self._watermarked_identity = id(result[0])
            return result

        def observe_save(path, audio, sample_rate):
            if (self._watermarked_identity is None or id(audio) != self._watermarked_identity
                    or safe_path(path) != self._path or "wav" in self._stages):
                refused(_FAILURE)
            if measure_tensor(audio, sample_rate) != self._stages["watermarked"]:
                refused(_FAILURE)
            self.session.check()
            saved = original_save(path, audio, sample_rate)
            if safe_path(saved, exists=True) != self._path:
                refused(_FAILURE)
            facts, sha256, size = measure_wav(saved)
            self._stages["wav"] = facts
            record = dict(schema=_SCHEMA, plan=self.session.plan.fingerprint,
                windows_ms=list(WINDOWS_MS), quiet_threshold_dbfs=QUIET_THRESHOLD_DBFS,
                trim=self._trim, stages=self._stages, wav=dict(sha256=sha256, file_bytes=size))
            _verify_record(record, self.session.plan)
            self.session.check()
            if type(self.session.plan) is QualityTailPlan:
                _retain_watermarked(self.session.plan, saved, record["wav"])
                self.session.check()
            publish_record(Path(self.session.plan.root) / "evidence/audio-tail.json", record)
            return saved

        try:
            runtime.find_flattening_point = observe_flattening
            cls.encode_batch = observe_encode
            voice_engine.save_wav = observe_save
            yield
        finally:
            voice_engine.save_wav = original_save
            cls.encode_batch = checked_encode
            runtime.find_flattening_point = original_trim

    def _verify_trimmed(self):
        decoded, trimmed = (self._stages[key] for key in ("decoded", "trimmed"))
        if (trimmed["sample_rate"] != decoded["sample_rate"]
                or trimmed["frames"] != min(decoded["frames"], _trim_sample_limit(self._trim))):
            refused(_FAILURE)


def _verify_trim(trim):
    integer_fields = ("latent_frames", "codec_hop_samples", "target_samples", "flattening_latent_frame")
    if (type(trim) is not dict or set(trim) != {*integer_fields, "predicted_latent_frames"}
            or any(type(trim[key]) is not int for key in integer_fields)
            or not _finite(trim["predicted_latent_frames"])
            or any(trim[key] <= 0 for key in integer_fields[:3])
            or not 0 <= trim["flattening_latent_frame"] <= trim["latent_frames"]
            or trim["target_samples"] != trim["codec_hop_samples"] * trim["latent_frames"]):
        refused(_FAILURE)


def _verify_metrics(stage):
    if type(stage) is not dict or set(stage) != {"frames", "sample_rate", "windows"}:
        refused(_FAILURE)
    frames, rate, windows = stage["frames"], stage["sample_rate"], stage["windows"]
    if (type(frames) is not int or frames <= 0 or type(rate) is not int or not 8000 <= rate <= 192000
            or type(windows) is not dict or set(windows) != {str(ms) for ms in WINDOWS_MS}):
        refused(_FAILURE)
    db_fields = ("peak_dbfs", "rms_dbfs", "last_sample_jump_dbfs")
    for ms in WINDOWS_MS:
        window = windows[str(ms)]
        if (type(window) is not dict
                or set(window) != {*db_fields, "frames", "last_sample_abs", "trailing_quiet_frames"}
                or type(window["frames"]) is not int or window["frames"] != min(frames, rate * ms // 1000)
                or type(window["trailing_quiet_frames"]) is not int
                or not 0 <= window["trailing_quiet_frames"] <= window["frames"]
                or not _finite(window["last_sample_abs"]) or window["last_sample_abs"] < 0
                or any(window[key] is not None and not _finite(window[key]) for key in db_fields)):
            refused(_FAILURE)


def _verify_record(record, plan):
    if (type(record) is not dict or set(record) != {
            "schema", "plan", "stages", "trim", "wav", "windows_ms", "quiet_threshold_dbfs"}
            or record["schema"] != _SCHEMA or record["plan"] != plan.fingerprint
            or record["windows_ms"] != list(WINDOWS_MS) or any(type(ms) is not int for ms in record["windows_ms"])
            or type(record["quiet_threshold_dbfs"]) is not int
            or record["quiet_threshold_dbfs"] != QUIET_THRESHOLD_DBFS):
        refused(_FAILURE)
    _verify_trim(record["trim"])
    stages = record["stages"]
    if type(stages) is not dict or set(stages) != set(_STAGES):
        refused(_FAILURE)
    for stage in stages.values():
        _verify_metrics(stage)
    decoded, trimmed, watermarked, wav = (stages[key] for key in _STAGES)
    if (any(stage["sample_rate"] != decoded["sample_rate"] for stage in stages.values())
            or trimmed["frames"] != min(decoded["frames"], _trim_sample_limit(record["trim"]))
            or not trimmed["frames"] == watermarked["frames"] == wav["frames"]):
        refused(_FAILURE)
    artifact = record["wav"]
    if (type(artifact) is not dict or set(artifact) != {"file_bytes", "sha256"}
            or type(artifact["sha256"]) is not str or re.fullmatch("[0-9a-f]{64}", artifact["sha256"]) is None
            or type(artifact["file_bytes"]) is not int or artifact["file_bytes"] < 44 + wav["frames"] * 2):
        refused(_FAILURE)


def _retain_watermarked(plan, source, metadata):
    with safe_path(source, exists=True).open("rb") as stream:
        data = stream.read(metadata["file_bytes"] + 1)
    if len(data) != metadata["file_bytes"] or sha256(data).hexdigest() != metadata["sha256"]:
        refused("s29_wav_changed")
    with safe_path(plan.retained_wav).open("xb") as stream:
        if stream.write(data) != len(data):
            refused("s29_wav_changed")
        stream.flush()
        os.fsync(stream.fileno())


def verify_retained_wav(plan, tail):
    try:
        path = safe_path(plan.retained_wav, exists=True)
        facts, fingerprint, size = measure_wav(path)
        if (facts["sample_rate"] == SAMPLE_RATE and facts == tail["stages"]["wav"]
                and tail["wav"] == dict(sha256=fingerprint, file_bytes=size)):
            return path
    except (OSError, TypeError, ValueError, KeyError):
        pass
    refused("s29_wav_changed")


def verify_tail_evidence(plan, wav_metadata, *, expected_sha256=None):
    """Match the four numeric stages to the fingerprint kept by SafeSink."""
    if not is_tail_plan(plan):
        refused(_FAILURE)
    try:
        raw = read_bounded(Path(plan.root) / "evidence/audio-tail.json")
        record = decode(raw)
        _verify_record(record, plan)
        if raw != record_bytes(record) or (expected_sha256 is not None and sha256(raw).hexdigest() != expected_sha256):
            refused(_FAILURE)
        expected = dict(record["wav"], frames=record["stages"]["wav"]["frames"],
                       sample_rate=record["stages"]["wav"]["sample_rate"],
                       encoding="PCM", channels=1, bits=16, block_align=2)
        if (type(wav_metadata) is not dict or set(wav_metadata) != set(expected)
                or any(type(wav_metadata[key]) is not type(value) or wav_metadata[key] != value
                       for key, value in expected.items())):
            refused(_FAILURE)
        if type(plan) is QualityTailPlan:
            verify_retained_wav(plan, record)
    except (OSError, TypeError, ValueError, OverflowError, KeyError, RecursionError, TtsWorkerError):
        refused(_FAILURE)
    return record
