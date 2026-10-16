"""低水準API adapterをfakeで検証。実torch/upstream/Codecはimportしない。"""

from pathlib import Path
import json
import struct
from types import SimpleNamespace

import pytest

from app.smoke.paths import IsolationError
from app.smoke.stage_b import LoadSlot
from app.smoke.stage_b_components import ComponentLoader, checkpoint_config


@pytest.fixture
def api():
    calls = []
    class Model:
        def __init__(self, config):
            calls.append(("model", config.latent_dim))
        def load_state_dict(self, state, **kwargs):
            calls.append(("state", kwargs))
        def to(self, **kwargs):
            calls.append(("to", kwargs))
        def eval(self):
            calls.append(("eval",))
    class Tokenizer:
        @staticmethod
        def from_pretrained(path, **kwargs):
            calls.append(("tokenizer", path, kwargs))
            return SimpleNamespace(vocab_size=99574)
    class Codec:
        @staticmethod
        def load(**kwargs):
            calls.append(("codec", kwargs))
            return SimpleNamespace(latent_dim=32)
    def weights(path, **kwargs):
        calls.append(("weights", path, kwargs))
        return {"model.weight": object()}
    return SimpleNamespace(ModelConfig=lambda **values: SimpleNamespace(**values), Model=Model,
        Tokenizer=Tokenizer, Codec=Codec, load_weights=weights, dtypes={"bf16": "fake-bf16"},
        read_config=lambda _: dict(latent_dim=32, text_add_bos=True, text_vocab_size=99574), calls=calls,
        move_dtype=lambda model, *, device, dtype: model.to(dtype=dtype))


def test_component_api_uses_only_local_files(api, tmp_path):
    loader = ComponentLoader(api, watermark="disabled")
    slots = [LoadSlot(stage) for stage in ("base", "tokenizer", "codec")]
    for slot in slots:
        loader.load(slot, [tmp_path / slot.stage / "pinned-file"], device="cuda:0", dtype="bf16")
    assert [call[0] for call in api.calls] == ["weights", "model", "state", "to", "to", "eval", "tokenizer", "codec"]
    assert api.calls[0][2] == {"device": "cpu"}
    assert api.calls[2][1] == {"strict": True}
    assert api.calls[3][1] == {"device": "cuda:0"}
    assert api.calls[4][1] == {"dtype": "fake-bf16"}
    assert api.calls[6][1:] == (str(tmp_path / "tokenizer"), {"add_bos": True, "local_files_only": True})
    assert api.calls[7][1] == dict(repo_id=str(tmp_path / "codec" / "pinned-file"), device="cuda:0",
        dtype="fake-bf16", deterministic_encode=True, deterministic_decode=True)
    for slot in reversed(slots):
        loader.close(slot)
        assert slot.resource is None
    assert loader.config is None


def test_partial_model_constructor_keeps_exact_slot(api, tmp_path):
    class Loss:
        def __init__(self, config):
            self.marker = object()
            raise RuntimeError("synthetic-constructor-return-loss")
    api.Model = Loss
    loader = ComponentLoader(api, watermark="disabled")
    slot = LoadSlot("base")
    with pytest.raises(RuntimeError):
        loader.load(slot, [tmp_path / "base"], device="cuda:0", dtype="bf16")
    assert isinstance(slot.resource["model"], Loss) and slot.resource["model"].marker is not None
    loader.close(slot)
    assert slot.resource is None


def test_lora_rejected_before_model_factory(api, tmp_path):
    api.load_weights = lambda *args, **kwargs: {"lora_A.weight": object()}
    loader = ComponentLoader(api, watermark="disabled")
    slot = LoadSlot("base")
    with pytest.raises(IsolationError, match="LoRA"):
        loader.load(slot, [tmp_path / "base"], device="cuda:0", dtype="bf16")
    assert not api.calls
    loader.close(slot)


@pytest.mark.parametrize("kind", ["tokenizer", "codec"])
def test_component_mismatch_refused(api, tmp_path, kind):
    loader = ComponentLoader(api, watermark="disabled")
    base = LoadSlot("base")
    loader.load(base, [tmp_path / "base"], device="cuda:0", dtype="bf16")
    if kind == "tokenizer":
        api.Tokenizer = SimpleNamespace(from_pretrained=lambda *a, **k: SimpleNamespace(vocab_size=1))
    else:
        api.Codec = SimpleNamespace(load=lambda **k: SimpleNamespace(latent_dim=1))
    slot = LoadSlot(kind)
    with pytest.raises(IsolationError, match="mismatch"):
        loader.load(slot, [tmp_path / kind], device="cuda:0", dtype="bf16")
    loader.close(slot)
    loader.close(base)


@pytest.mark.parametrize("damage", [None, "caption", "tokenizer", "truncated"])
def test_static_checkpoint_header(tmp_path, damage):
    config = dict(latent_dim=32, use_caption_condition=False, text_tokenizer_repo="llm-jp/llm-jp-3-150m", max_text_len=256)
    if damage == "caption":
        config["use_caption_condition"] = True
    if damage == "tokenizer":
        config["text_tokenizer_repo"] = "unprepared/repo"
    raw = json.dumps({"__metadata__": {"config_json": json.dumps(config)}}).encode("utf-8")
    file = tmp_path / "synthetic.safetensors"
    file.write_bytes(struct.pack("<Q", len(raw)) + (raw[:-1] if damage == "truncated" else raw))
    if damage:
        with pytest.raises(IsolationError):
            checkpoint_config(file)
    else:
        assert checkpoint_config(file) == {k: v for k, v in config.items() if k != "max_text_len"}
