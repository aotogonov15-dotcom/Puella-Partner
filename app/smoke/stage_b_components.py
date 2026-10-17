"""低水準component APIへのadapter。明示binding以外は自動選択しない。"""

import json
import struct

from app.smoke.paths import IsolationError


def checkpoint_config(path):
    """safetensorsのJSON headerのみ読む。tensor/unpickle処理を実行しない。"""
    with path.open("rb") as file:
        length = file.read(8)
        if len(length) != 8:
            raise IsolationError("missing checkpoint header")
        size = struct.unpack("<Q", length)[0]
        if not 0 < size <= 16 * 1024 * 1024:
            raise IsolationError("invalid checkpoint header size")
        raw = file.read(size)
        if len(raw) != size:
            raise IsolationError("truncated checkpoint header")
    config = json.loads(json.loads(raw)["__metadata__"]["config_json"])
    if not isinstance(config, dict):
        raise IsolationError("invalid checkpoint configuration")
    # These two fields are inference limits rather than ModelConfig fields.
    config.pop("max_text_len", None)
    config.pop("max_caption_len", None)
    if (config.get("use_caption_condition") is not False or config.get("latent_dim") != 32
            or config.get("text_tokenizer_repo") != "llm-jp/llm-jp-3-150m"):
        raise IsolationError("checkpoint requires unprepared dependencies")
    return config


class ComponentLoader:
    """Fake/実APIを明示注入する同期adapter。

    api requires ModelConfig, Model, Tokenizer, Codec, load_weights, dtypes and
    read_config and move_dtype. The reviewed bindings are upstream ModelConfig/TextToLatentRFDiT,
    PretrainedTextTokenizer constructor/DACVAECodec and safetensors.torch.load_file.
    The Stage B tokenizer binding uses the pinned public fast-tokenizer class.
    No VoiceEngine, InferenceRuntime, watermarker, generation or LoRA binding.
    """
    def __init__(self, api, *, watermark, observe=lambda event: None):
        if watermark != "disabled":
            raise IsolationError("component watermark must be explicitly disabled")
        self.api = api
        self.config = None
        self.observe = observe
        self.loaded, self.closed = [], []

    def load(self, slot, files, *, device, dtype):
        # Publish the resource holder before any factory/file/native call.
        held = {}
        slot.resource = held
        if slot.stage == "base":
            if self.config is not None or len(files) != 1:
                raise IsolationError("base already loaded or ambiguous")
            values = self.api.read_config(files[0])
            self.config = self.api.ModelConfig(**values)
            held["weights"] = self.api.load_weights(str(files[0]), device="cpu")
            if any("lora" in key.lower() for key in held["weights"]):
                raise IsolationError("LoRA weights refused")
            # Retain the exact model before __init__, device transfer or load.
            model = self.api.Model.__new__(self.api.Model)
            held["model"] = model
            model.__init__(self.config)
            model.load_state_dict(held["weights"], strict=True)
            self.observe("before_base_transfer")
            model.to(device=device)
            self.observe("after_base_transfer")
            self.observe("before_dtype_conversion")
            self.api.move_dtype(model, device=device, dtype=self.api.dtypes[dtype])
            self.observe("after_dtype_conversion")
            model.eval()
            held.pop("weights")
        elif slot.stage == "tokenizer":
            if self.config is None or len({p.parent for p in files}) != 1:
                raise IsolationError("base configuration and one tokenizer snapshot required")
            held["tokenizer"] = self.api.Tokenizer.from_pretrained(
                str(files[0].parent), add_bos=bool(self.config.text_add_bos), local_files_only=True)
            if held["tokenizer"].vocab_size != self.config.text_vocab_size:
                raise IsolationError("tokenizer vocabulary mismatch")
        elif slot.stage == "codec":
            if self.config is None or len(files) != 1:
                raise IsolationError("base configuration and one codec required")
            # The real binding preserves DACVAECodec.load's dummy encode. Only an
            # explicitly acknowledged isolated real run may reach this call.
            held["codec"] = self.api.Codec.load(repo_id=str(files[0]), device=device,
                dtype=self.api.dtypes[dtype], deterministic_encode=True, deterministic_decode=True)
            if held["codec"].latent_dim != self.config.latent_dim:
                raise IsolationError("codec latent dimension mismatch")
        else:
            raise IsolationError("unknown load-only stage")
        self.loaded.append(slot.stage)

    def close(self, slot):
        # GPU allocator reserved memory may remain until the diagnostic process
        # physically exits. Clearing Python references is not that return evidence.
        slot.resource.clear()
        slot.resource = None
        if slot.stage == "base":
            self.config = None
        self.closed.append(slot.stage)
