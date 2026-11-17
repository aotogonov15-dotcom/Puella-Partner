"""S10 launch/entry/voice contracts, synthetic paths/modules/assets only."""
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import (
    LaunchSpec, TtsTimeouts, VoiceSnapshot, production_synthesizer_factory,
    synthetic_launch_spec, validate_launch_layout,
)
from app.normal import irodori_entry as entry
from app.normal.tts_worker import WorkerSynthesizer, TtsWorkerError, _FixedFakePeer, offline_synthesizer_factory


@pytest.fixture
def spec(tmp_path):
    return synthetic_launch_spec(output_root=str(tmp_path / "audio"))


def test_spec_and_factory_allocate_nothing_read_no_assets_or_environment(monkeypatch, spec):
    def forbidden(*args, **kwargs):
        pytest.fail("runtime/asset access during composition")
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "stat", forbidden)
    monkeypatch.setattr(Path, "resolve", forbidden)
    monkeypatch.setattr(entry.importlib, "import_module", forbidden)
    snapshot = VoiceSnapshot(settings={"seed": 7}, revision=2)
    factory = production_synthesizer_factory(spec, voices={"a": snapshot})
    synth = factory()
    assert not synth.ready and synth._peer is None
    assert spec.command[1:5] == ("-I", "-S", "-B", "-u")
    assert spec.command[-1].endswith("irodori_entry.py")
    assert not any(path in spec.command for path in (spec.checkpoint, spec.codec, spec.tokenizer))
    assert "OPENAI_API_KEY" not in spec.environment
    assert spec.environment["HF_HUB_OFFLINE"] == "1"
    assert spec.environment["TRANSFORMERS_OFFLINE"] == "1"
    assert spec.environment["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "1"
    assert factory.revision.startswith("irodori:")


def test_spec_voice_and_timeout_immutable_canonical_roundtrip(spec):
    assert LaunchSpec.from_bootstrap_frame(spec.bootstrap_frame).record() == spec.record()
    assert entry.read_bootstrap(io.BytesIO(spec.bootstrap_frame)).revision == spec.revision
    with pytest.raises(FrozenInstanceError):
        spec.model_id = "changed"
    with pytest.raises(TypeError):
        spec.environment["SECRET"] = "value"
    original = {"seed": 42}
    ref = {"files": [str(Path(spec.output_root).parent / "reference.bin")],
           "preprocessing": {"max_ref_seconds": None}}
    voice = VoiceSnapshot(original, ref, revision=3)
    original["seed"] = 1
    ref["files"][0] = "replaced"
    voice.settings["seed"] = 2
    voice.reference["files"][0] = "replaced again"
    assert voice.settings == {"seed": 42}
    assert voice.reference["preprocessing"]["max_ref_seconds"] == 0.0
    assert voice.reference["files"][0].endswith("reference.bin")
    changed = replace(spec, timeouts=replace(spec.timeouts, preload=181))
    assert changed.revision != spec.revision
    assert production_synthesizer_factory(spec, voices={"a": voice}).revision != production_synthesizer_factory(spec).revision


def test_program_files_is_explicit_bootstrap_input_without_ambient_or_asset_reads(spec, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("launch composition must not inspect the environment or filesystem")
    class NoEnvironment:
        __iter__ = __getitem__ = get = forbidden
    explicit = str(Path(spec.output_root).parent / "explicit-program-files")
    with monkeypatch.context() as guard:
        guard.setattr(os, "environ", NoEnvironment())
        for name in ("open", "stat", "resolve"):
            guard.setattr(Path, name, forbidden)
        configured = replace(spec, program_files=explicit)
        decoded = LaunchSpec.from_bootstrap_frame(configured.bootstrap_frame)
        actual_environment = dict(decoded.environment)
        record = decoded.record()
    assert record["schema"] == "puella-normal-irodori-launch-v3"
    assert record["program_files"] == actual_environment["ProgramFiles"] == explicit
    assert configured.revision != spec.revision
    assert production_synthesizer_factory(configured).revision != production_synthesizer_factory(spec).revision
    assert actual_environment.keys() == spec.environment.keys()
    assert {k: v for k, v in actual_environment.items() if k != "ProgramFiles"} == {
        k: v for k, v in spec.environment.items() if k != "ProgramFiles"}
    assert explicit not in configured.required_directories


@pytest.mark.parametrize("case", ["v1-schema", "v2-schema", "missing-program-files", "extra-field"])
def test_launch_v3_rejects_stale_or_incomplete_wire_configuration(spec, case):
    record = spec.record()
    if case == "v1-schema":
        record["schema"] = "puella-normal-irodori-launch-v1"
        del record["program_files"]
    elif case == "v2-schema":
        record["schema"] = "puella-normal-irodori-launch-v2"
    elif case == "missing-program-files":
        del record["program_files"]
    else:
        record["ambient_environment"] = {}
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    with pytest.raises(ValueError, match="^irodori_config_refused$"):
        LaunchSpec.from_bootstrap_frame(raw)


@pytest.mark.parametrize("value", [None, "", "relative", "C:relative", "https://example/program-files"])
def test_program_files_requires_explicit_absolute_local_path(spec, value):
    with pytest.raises(ValueError, match="^irodori_path_refused$"):
        replace(spec, program_files=value)


@pytest.mark.parametrize("root", ["output_root", "work_root"])
@pytest.mark.parametrize("relation", ["same", "inside", "contains"])
def test_program_files_shared_root_cannot_overlap_writable_roots(spec, root, relation):
    writable = Path(getattr(spec, root))
    program_files = writable if relation == "same" else (
        writable / "shared-programs" if relation == "inside" else writable.parent)
    with pytest.raises(ValueError, match="^irodori_root_collision$"):
        replace(spec, program_files=str(program_files))


@pytest.mark.parametrize("case", ["missing", "changed", "duplicate-case", "windows-case"])
def test_child_environment_correlates_explicit_program_files(spec, case):
    environment = dict(spec.environment)
    if case == "missing":
        del environment["ProgramFiles"]
    elif case == "changed":
        environment["ProgramFiles"] = str(Path(spec.program_files).with_name("different-programs"))
    elif case == "duplicate-case":
        environment["PROGRAMFILES"] = environment["ProgramFiles"]
    else:
        environment = {key.upper(): value for key, value in environment.items()}
    assert entry._matches_environment(environment, spec.environment) is (case == "windows-case")


def test_inductor_cache_uses_owned_layout_without_username_inheritance(spec):
    cache = str(Path(spec.work_root) / "cache/inductor")
    assert spec.environment["TORCHINDUCTOR_CACHE_DIR"] == cache
    assert cache in spec.required_directories
    assert not {"USERNAME", "USER", "LOGNAME"} & set(spec.environment)
    # Refuse admission until the separately prepared owned cache exists.
    with pytest.raises(ValueError, match="^irodori_layout_unavailable$"):
        validate_launch_layout(spec, is_directory=lambda path: path != cache)
    assert validate_launch_layout(spec, is_directory=lambda path: True) is spec
    moved = replace(spec, work_root=str(Path(spec.work_root).with_name("other-scratch")))
    assert moved.environment["TORCHINDUCTOR_CACHE_DIR"] == str(Path(moved.work_root) / "cache/inductor")
    assert moved.environment["TORCHINDUCTOR_CACHE_DIR"] != cache and moved.revision != spec.revision


@pytest.mark.parametrize("case", ["missing", "changed"])
def test_child_environment_rejects_unbound_inductor_cache(spec, case):
    environment = dict(spec.environment)
    if case == "missing":
        del environment["TORCHINDUCTOR_CACHE_DIR"]
    else:
        environment["TORCHINDUCTOR_CACHE_DIR"] = str(Path(spec.output_root).parent / "ambient-cache")
    assert not entry._matches_environment(environment, spec.environment)


@pytest.mark.parametrize("value", [0, -1, True, float("inf"), float("nan"), 3601])
def test_timeouts_are_finite_bounded(value):
    with pytest.raises(ValueError):
        TtsTimeouts(generate=value)


@pytest.mark.parametrize("field,value", [("model_id", "C:/model"), ("checkpoint", "https://example/model"),
    ("checkpoint", "C:relative"), ("checkpoint", "C:/data/../model"),
    ("model_device", "auto"), ("caption_tokenizer", "C:/caption")])
def test_spec_rejects_ambiguous_unpinned_configuration(spec, field, value):
    with pytest.raises(ValueError):
        replace(spec, **{field: value})


def test_config_is_bounded_duplicate_free_and_canonical(spec):
    for raw in (b"{}\n", spec.bootstrap_frame.rstrip(), b"x" * 65537,
                b'{"schema":"one","schema":"two"}\n',
                b" " + spec.bootstrap_frame):
        with pytest.raises((ValueError, TypeError)):
            LaunchSpec.from_bootstrap_frame(raw)
    stream = io.BytesIO(b"x" * 100000)
    with pytest.raises(ValueError):
        entry.read_bootstrap(stream)
    assert stream.tell() == 65537


def test_root_and_reference_output_collisions_rejected(spec):
    with pytest.raises(ValueError, match="collision"):
        replace(spec, checkpoint=str(Path(spec.output_root) / "model.safetensors"))
    with pytest.raises(ValueError, match="collision"):
        replace(spec, work_root=spec.output_root)
    voice = VoiceSnapshot(reference={"files": [str(Path(spec.output_root) / "ref.wav")]})
    with pytest.raises(ValueError, match="collision"):
        production_synthesizer_factory(spec, voices={"a": voice})
    with pytest.raises(ValueError, match="single_reference"):
        VoiceSnapshot(reference={"files": [spec.checkpoint, spec.codec]})


def test_real_entry_and_both_standard_factories_remain_closed(spec):
    with pytest.raises(entry.EntryClosed, match="real_tts_closed"):
        entry.assemble_entry(spec)
    with pytest.raises(entry.EntryClosed, match="real_tts_closed"):
        entry.assemble_bootstrap(io.BytesIO(spec.bootstrap_frame))
    with pytest.raises(SystemExit, match="real_tts_closed"):
        entry.main()
    with pytest.raises(TtsWorkerError, match="real_tts_closed"):
        WorkerSynthesizer(model_id="irodori-v3-local").prepare("a")
    # Default NativePeer must not be able to start a real runtime either.
    synth = production_synthesizer_factory(spec)()
    try:
        with pytest.raises(TtsWorkerError):
            synth.prepare("a")
        assert not synth.ready
    finally:
        synth.close()


def test_opaque_model_factory_receives_spec_fake_models_stay_two_choices(spec, tmp_path):
    configured = replace(spec, model_id="irodori-v3-local")
    with pytest.raises(TtsWorkerError, match="audio_model_refused"):
        offline_synthesizer_factory(configured.model_id)
    with pytest.raises(TtsWorkerError, match="audio_model_refused"):
        _FixedFakePeer(configured.model_id)
    peers = []
    def make(got):
        assert got is configured
        peer = _FixedFakePeer("synthetic-a")
        peers.append(peer)
        return peer
    factory = production_synthesizer_factory(configured, peer_factory=make)
    synth = factory()
    Path(spec.output_root).mkdir()
    try:
        synth.prepare("a")
        assert synth.ready
        synth.generate("synthetic", Path(spec.output_root) / "tone.wav")
    finally:
        synth.close()
    assert len(peers) == 1 and peers[0].returned


def test_character_settings_reference_and_revision_fixed_per_prepare(spec, tmp_path):
    reference = tmp_path / "synthetic-reference.bin"
    reference.write_bytes(b"synthetic reference")
    voices = {
        "a": VoiceSnapshot({"seed": 7, "max_ref_seconds": None},
                            {"files": [str(reference)]}, revision="a-v1"),
        "b": VoiceSnapshot({"seed": 19}, revision="b-v1"),
    }
    peers, frames = [], []
    def make(got):
        peer = _FixedFakePeer("synthetic-a")
        request = peer.request
        def capture(frame, cancel_event=None):
            frames.append(frame)
            return request(frame, cancel_event)
        peer.request = capture
        peers.append(peer)
        return peer
    factory = production_synthesizer_factory(spec, voices=voices, peer_factory=make)
    voices.clear()
    synth = factory()
    Path(spec.output_root).mkdir()
    try:
        synth.prepare("a")
        synth._settings["seed"] = 99  # Legacy mutable source cannot alter accepted settings.
        synth.generate("synthetic a", Path(spec.output_root) / "a.wav")
        first = [f for f in frames if f["type"] == "generate"][-1]
        assert first["settings"]["seed"] == 7
        assert first["reference"]["preprocessing"]["max_ref_seconds"] == 0
        synth.prepare("b")
        assert peers[0].returned
        synth.generate("synthetic b", Path(spec.output_root) / "b.wav")
        second = [f for f in frames if f["type"] == "generate"][-1]
        assert second["settings"] == {"seed": 19} and second["no_ref"] is True
        with pytest.raises(TtsWorkerError, match="voice_unavailable"):
            synth.prepare("missing")
    finally:
        synth.close()
    assert all(peer.returned for peer in peers)


def test_unsupported_lora_is_preserved_and_rejected_before_peer(spec):
    lora = {"asset": "future.safetensors", "compatibility": {"backend": "irodori"}}
    voice = VoiceSnapshot(lora=lora)
    lora["asset"] = "changed"
    assert voice.lora["asset"] == "future.safetensors"
    calls = []
    synth = production_synthesizer_factory(spec, voices={"a": voice},
                                          peer_factory=lambda spec: calls.append(spec))()
    with pytest.raises(TtsWorkerError, match="lora_unsupported"):
        synth.prepare("a")
    assert not calls and synth._peer is None


class SyntheticBindings:
    """Module importer never delegates to Python imports or real assets."""
    def __init__(self, spec, *, fail_watermark=False, absent=None):
        self.spec, self.events, self.files, self.keys, self.token_calls = spec, [], [], [], []
        self.streams = (io.StringIO(), io.StringIO(), io.StringIO())
        owner = self
        class Tokenizer:
            def __init__(self, *, tokenizer, add_bos):
                self.tokenizer, self.add_bos = tokenizer, add_bos
            @classmethod
            def from_pretrained(cls, *args, **kwargs):
                pytest.fail("original remote tokenizer called")
        class Fast:
            @staticmethod
            def from_pretrained(path, **kwargs):
                owner.token_calls.append((path, kwargs))
                return SimpleNamespace(is_fast=True)
        class Watermarker:
            @staticmethod
            def _load_backend(**kwargs):
                pytest.fail("default watermark fallback called")
            @property
            def ready(self):
                return True
            def encode_batch(self, audios, **kwargs):
                return audios
        class Engine:
            def __init__(self, ref, output_dir):
                self._runtime = None
            def generate(self):
                return "original generate"
            def close(self):
                owner.events.append("engine_close")
        class Runtime:
            @staticmethod
            def from_key(key):
                owner.keys.append(key)
                owner.modules["irodori_tts.tokenizer"].PretrainedTextTokenizer.from_pretrained(
                    spec.tokenizer_repo, local_files_only=False)
                if spec.caption_tokenizer is not None:
                    Tokenizer.from_pretrained(spec.caption_tokenizer_repo, local_files_only=False)
                Watermarker._load_backend(device=spec.codec_device, model_type="44.1k")
                return SimpleNamespace(runtime_generation="synthetic-runtime")
        def get_model(**kwargs):
            owner.events.append(("watermark", kwargs))
            return None if fail_watermark else object()
        def run_worker(*streams, engine_factory):
            owner.events.append("run_worker")
            engine = engine_factory(None, spec.output_root)
            try:
                engine.load()
                engine.load()
                assert engine.generate() == "original generate"
                # The dependency fallback path cannot download even from here.
                with pytest.raises(RuntimeError, match="download_refused"):
                    owner.modules["huggingface_hub"].snapshot_download("anything")
            finally:
                engine.close()
        self.modules = {
            "huggingface_hub": SimpleNamespace(hf_hub_download=lambda *a: None, snapshot_download=lambda *a: None),
            "irodori_tts.tokenizer": SimpleNamespace(PretrainedTextTokenizer=Tokenizer),
            "irodori_tts.watermark": SimpleNamespace(SilentCipherWatermarker=Watermarker),
            "irodori_tts.voice_engine": SimpleNamespace(VoiceEngine=Engine),
            "irodori_tts.inference_runtime": SimpleNamespace(RuntimeKey=lambda **kw: kw, InferenceRuntime=Runtime),
            "irodori_tts.local_worker": SimpleNamespace(_configure_standard_streams=lambda *s: owner.events.append("streams"), run_worker=run_worker),
            "transformers": SimpleNamespace(PreTrainedTokenizerFast=Fast),
            "silentcipher": SimpleNamespace(get_model=get_model),
        }
        self.absent = absent

    @contextmanager
    def runtime_scope(self, spec):
        assert spec.record() == self.spec.record()
        self.events.append("scope_enter")
        try:
            yield
        finally:
            self.events.append("scope_exit")

    def require_file(self, path):
        self.files.append(path)
        if self.absent and path.endswith(self.absent):
            raise RuntimeError("synthetic_missing_asset")

    def import_module(self, name):
        self.events.append(("import", name))
        return self.modules[name]


def test_same_entry_assembly_binds_all_local_runtime_components(spec):
    spec = replace(spec, caption_tokenizer=str(Path(spec.tokenizer).parent / "caption"),
                   caption_tokenizer_repo="synthetic/caption")
    bindings = SyntheticBindings(spec)
    before_hub = bindings.modules["huggingface_hub"].hf_hub_download
    tokenizer = bindings.modules["irodori_tts.tokenizer"].PretrainedTextTokenizer
    before_tokenizer = tokenizer.__dict__["from_pretrained"]
    entry.assemble_entry(spec, bindings=bindings)
    assert bindings.events[0] == "scope_enter" and bindings.events[-1] == "scope_exit"
    assert bindings.events.index("streams") < bindings.events.index("run_worker")
    assert len(bindings.keys) == 1
    key = bindings.keys[0]
    assert key["checkpoint"] == spec.checkpoint and key["codec_repo"] == spec.codec
    assert key["model_device"] == spec.model_device and key["model_precision"] == spec.model_precision
    assert key["compile_model"] is False and key["codec_deterministic_decode"] is True
    assert [p for p, kw in bindings.token_calls] == [spec.tokenizer, spec.caption_tokenizer]
    assert all(kw == dict(local_files_only=True, trust_remote_code=False, token=False)
               for p, kw in bindings.token_calls)
    kwargs = [e[1] for e in bindings.events if isinstance(e, tuple) and e[0] == "watermark"][0]
    assert kwargs["ckpt_path"] == spec.silentcipher_root
    assert kwargs["config_path"] == str(Path(spec.silentcipher_root) / "hparams.yaml")
    assert bindings.modules["huggingface_hub"].hf_hub_download is before_hub
    assert tokenizer.__dict__["from_pretrained"] is before_tokenizer
    assert spec.checkpoint in bindings.files and spec.codec in bindings.files


def test_entry_close_markers_observe_scope_return_on_same_lane(spec):
    from threading import get_ident
    bindings = SyntheticBindings(spec)
    tokenizer = bindings.modules["irodori_tts.tokenizer"].PretrainedTextTokenizer
    original_tokenizer = tokenizer.__dict__["from_pretrained"]
    original_hub = bindings.modules["huggingface_hub"].snapshot_download
    observations = []
    def observe(phase):
        observations.append((phase, get_ident(),
            tokenizer.__dict__["from_pretrained"] is original_tokenizer,
            bindings.modules["huggingface_hub"].snapshot_download is original_hub,
            bindings.events[-1]))
    entry.assemble_entry(spec, bindings=bindings, close_observer=observe)
    assert observations == [
        ("worker_returned", get_ident(), False, False, "engine_close"),
        ("dependencies_released", get_ident(), True, False, "engine_close"),
        ("runtime_released", get_ident(), True, True, "scope_exit"),
    ]


@pytest.mark.parametrize("phase", ["worker_returned", "dependencies_released", "runtime_released"])
@pytest.mark.parametrize("interruption", [OSError, KeyboardInterrupt, SystemExit])
def test_entry_close_observation_failure_restores_all_scopes_before_raising(spec, phase, interruption):
    bindings = SyntheticBindings(spec)
    original_hub = bindings.modules["huggingface_hub"].snapshot_download
    tokenizer = bindings.modules["irodori_tts.tokenizer"].PretrainedTextTokenizer
    original_tokenizer = tokenizer.__dict__["from_pretrained"]
    observed = []
    def observe(current):
        observed.append(current)
        if current == phase:
            raise interruption("private diagnostic exception")
    with pytest.raises(RuntimeError, match="^irodori_close_evidence_failed$"):
        entry.assemble_entry(spec, bindings=bindings, close_observer=observe)
    assert observed == ["worker_returned", "dependencies_released", "runtime_released"]
    assert bindings.events[-2:] == ["engine_close", "scope_exit"]
    assert bindings.modules["huggingface_hub"].snapshot_download is original_hub
    assert tokenizer.__dict__["from_pretrained"] is original_tokenizer


def test_entry_observation_failure_does_not_replace_runtime_scope_failure(spec):
    class FailedScope(SyntheticBindings):
        @contextmanager
        def runtime_scope(self, spec):
            with super().runtime_scope(spec):
                yield
            raise ValueError("synthetic scope return failure")
    bindings = FailedScope(spec)
    def unavailable(phase):
        raise KeyboardInterrupt("private diagnostic exception")
    with pytest.raises(ValueError, match="^synthetic scope return failure$"):
        entry.assemble_entry(spec, bindings=bindings, close_observer=unavailable)
    assert bindings.events[-2:] == ["engine_close", "scope_exit"]


@pytest.mark.parametrize("options,error", [({"fail_watermark": True}, "watermark_unavailable"),
                                           ({"absent": "weights.pth"}, "missing_asset"),
                                           ({"absent": "enc_c.ckpt"}, "missing_asset")])
def test_entry_failures_never_fallback_and_restore_scopes(spec, options, error):
    bindings = SyntheticBindings(spec, **options)
    before = bindings.modules["huggingface_hub"].snapshot_download
    with pytest.raises(RuntimeError, match=error):
        entry.assemble_entry(spec, bindings=bindings)
    assert bindings.events[-2:] == ["engine_close", "scope_exit"]
    assert bindings.modules["huggingface_hub"].snapshot_download is before


def test_unknown_tokenizer_repo_refused_without_loading_other_snapshot(spec):
    bindings = SyntheticBindings(spec)
    tokenizer = bindings.modules["irodori_tts.tokenizer"]
    watermark = bindings.modules["irodori_tts.watermark"]
    with entry.bind_local_dependencies(spec, tokenizer, watermark,
            importer=bindings.import_module, require_file=bindings.require_file):
        with pytest.raises(RuntimeError, match="tokenizer_refused"):
            tokenizer.PretrainedTextTokenizer.from_pretrained("unlisted/tokenizer")
    assert not bindings.token_calls


def test_bootstrap_consumes_one_bounded_config_without_echo_or_v4_frame_loss(spec):
    bindings = SyntheticBindings(spec)
    protocol = b'{"type":"preload","id":"synthetic"}\n'
    stream = io.BytesIO(spec.bootstrap_frame + protocol)
    result = entry.assemble_bootstrap(stream, bindings=bindings)
    assert result.record() == spec.record()
    assert stream.read() == protocol
    assert bindings.streams[1].getvalue() == ""


@pytest.mark.parametrize('windows_case', [False, True])
def test_candidate_runtime_scope_holds_dll_handles_and_restores_paths(spec, monkeypatch, windows_case):
    spec = replace(spec, dll_directories=(str(Path(spec.site_packages).parent / "dll"),))
    events = []
    @contextmanager
    def dll(path):
        events.append(("dll_open", path))
        try:
            yield
        finally:
            events.append(("dll_close", path))
    original_path = ["synthetic-stdlib"]
    fake_sys = SimpleNamespace(argv=["irodori_entry.py"],
        flags=SimpleNamespace(isolated=1, no_site=1), dont_write_bytecode=True,
        executable=spec.interpreter, path=list(original_path))
    environment={k.upper() if windows_case else k:v for k,v in spec.environment.items()}
    fake_os = SimpleNamespace(environ=environment, add_dll_directory=dll)
    real_path = Path
    class Paths:
        def __new__(cls, value):
            return real_path(value)
        @staticmethod
        def cwd():
            return real_path(spec.cwd)
    monkeypatch.setattr(entry, "sys", fake_sys)
    monkeypatch.setattr(entry, "os", fake_os)
    monkeypatch.setattr(entry, "Path", Paths)
    bindings = entry._LocalRuntimeBindings((None, None, None))
    with pytest.raises(RuntimeError, match="synthetic_failure"):
        with bindings.runtime_scope(spec):
            assert fake_sys.path == [spec.source_root, spec.site_packages, *original_path]
            assert events == [("dll_open", spec.dll_directories[0])]
            raise RuntimeError("synthetic_failure")
    assert fake_sys.path == original_path
    assert events[-1] == ("dll_close", spec.dll_directories[0])
    fake_os.environ["OPENAI_API_KEY"] = "synthetic-unused"
    with pytest.raises(RuntimeError, match="process_context"):
        with bindings.runtime_scope(spec):
            pytest.fail("extra environment allowed")


def test_reference_preprocessing_requires_mapping(spec):
    with pytest.raises(ValueError, match="reference_refused"):
        VoiceSnapshot(reference={"files": [spec.checkpoint], "preprocessing": [["ref_ensure_max", True]]})


def test_factory_revision_distinguishes_closed_and_injected_compositions(spec):
    one, two = lambda spec: None, lambda spec: None
    closed = production_synthesizer_factory(spec).revision
    injected = production_synthesizer_factory(spec, peer_factory=one).revision
    assert closed != injected
    assert injected == production_synthesizer_factory(spec, peer_factory=one).revision
    assert injected != production_synthesizer_factory(spec, peer_factory=two).revision


def test_real_main_guard_precedes_repo_path_stream_or_binding_access(monkeypatch):
    class Forbidden:
        def __getattr__(self, name):
            pytest.fail("closed main accessed process state")
    monkeypatch.setattr(entry, "sys", Forbidden())
    with pytest.raises(SystemExit, match="real_tts_closed"):
        entry.main()


def test_same_main_wires_guard_repo_path_streams_bindings_and_bootstrap(monkeypatch, spec):
    events = []
    stream = io.BytesIO(spec.bootstrap_frame)
    fake_sys = SimpleNamespace(path=["synthetic-stdlib"], stdin=SimpleNamespace(buffer=stream),
                               stdout=io.StringIO(), stderr=io.StringIO())
    repo = str(Path(entry.__file__).absolute().parents[2])
    expected_streams = (fake_sys.stdin, fake_sys.stdout, fake_sys.stderr)
    sentinel = object()
    def guard():
        events.append("guard")
        assert fake_sys.path == ["synthetic-stdlib"]
    def bindings(streams):
        events.append("bindings")
        assert fake_sys.path == [repo, "synthetic-stdlib"]
        assert streams == expected_streams
        return sentinel
    def assemble(input_stream, *, bindings):
        events.append("assemble")
        assert input_stream is stream and bindings is sentinel
        assert entry.read_bootstrap(input_stream).record() == spec.record()
        return "synthetic-main-result"
    monkeypatch.setattr(entry, "sys", fake_sys)
    monkeypatch.setattr(entry, "require_entry_launch", guard)
    monkeypatch.setattr(entry, "_LocalRuntimeBindings", bindings)
    monkeypatch.setattr(entry, "assemble_bootstrap", assemble)
    assert entry.main() == "synthetic-main-result"
    assert events == ["guard", "bindings", "assemble"]
    assert not fake_sys.stdout.getvalue() and not fake_sys.stderr.getvalue()


def test_layout_precondition_uses_explicit_directory_set_without_creating(spec, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("filesystem accessed instead of injected directory predicate")
    monkeypatch.setattr(Path, "mkdir", forbidden)
    monkeypatch.setattr(Path, "stat", forbidden)
    checked = []
    def existing(path):
        checked.append(path)
        return True
    assert validate_launch_layout(spec, is_directory=existing) is spec
    assert tuple(checked) == spec.required_directories
    assert spec.cwd in checked and spec.output_root in checked
    assert spec.environment["TEMP"] in checked and spec.environment["HF_HOME"] in checked
    with pytest.raises(ValueError, match="layout_unavailable"):
        validate_launch_layout(spec, is_directory=lambda path: path != spec.cwd)



def test_extra_environment_is_rejected_without_reading_its_values(spec):
    class KeyOnlyEnvironment:
        def __iter__(self):
            return iter([*spec.environment, 'OPENAI_API_KEY'])
        def __getitem__(self, key):
            pytest.fail('unexpected environment value inspected')
    assert not entry._matches_environment(KeyOnlyEnvironment(),spec.environment)


def test_case_normalization_does_not_accept_duplicate_names_or_changed_values(spec):
    duplicate=dict(spec.environment)
    duplicate['SYSTEMROOT']=duplicate['SystemRoot']
    assert not entry._matches_environment(duplicate,spec.environment)
    changed={k.upper():v for k,v in spec.environment.items()}
    changed['SYSTEMROOT']='synthetic-different-system-root'
    assert not entry._matches_environment(changed,spec.environment)
