"""隔離Fake子へ合成component APIだけを注入する回帰専用入口。"""

from pathlib import Path
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).absolute().parents[1]))
from app.smoke import stage_b, stage_b_child, stage_b_measurements
from app.smoke.stage_b_components import ComponentLoader


class FakeOOM(Exception):
    pass


class PoisonClose(RuntimeError):
    @property
    def errno(self):
        raise RuntimeError("synthetic-secret")


def main():
    stage, kind, cleanup, config, name, scenario = sys.argv[1:]
    assert stage in stage_b.STAGES and kind in {"python", "oom", "exit2"}
    assert cleanup in {"complete", "failed", "hang", "diagnostic_failure", "report_failure", "publication_failure"} and scenario == "success"
    import json
    selected = json.loads(Path(config).read_text())
    assert selected["backend"] == "fake" and selected["synthetic"] is True
    def fail():
        raise {"python": RuntimeError("synthetic-secret"), "oom": FakeOOM("synthetic-secret"),
               "exit2": SystemExit(2)}[kind]
    class Model:
        def __init__(self, config):
            pass
        def load_state_dict(self, *args, **kwargs):
            pass
        def to(self, **kwargs):
            if stage == "base":
                fail()
        def eval(self):
            pass
    class Tokenizer:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            if stage == "tokenizer":
                fail()
            return SimpleNamespace(vocab_size=5)
    class Codec:
        @staticmethod
        def load(**kwargs):
            if stage == "codec":
                fail()
            return SimpleNamespace(latent_dim=32)
    api = SimpleNamespace(ModelConfig=lambda **v: SimpleNamespace(**v), Model=Model, Tokenizer=Tokenizer,
        Codec=Codec, read_config=lambda _: dict(latent_dim=32, text_vocab_size=5, text_add_bos=True),
        load_weights=lambda *a, **kw: {}, dtypes={"bf16": "fake-bf16"}, move_dtype=lambda *a, **kw: None)
    def factory(scenario, observe):
        loader = ComponentLoader(api, watermark="disabled", observe=observe)
        original = loader.close
        def close(slot):
            if slot.stage == stage:
                if cleanup == "failed":
                    raise OSError("synthetic-secret")
                if cleanup == "diagnostic_failure":
                    raise PoisonClose("synthetic-secret")
                if cleanup == "hang":
                    (Path(config).parent / "diagnostics" / (name + ".cleanup-entered")).write_text("ready")
                while cleanup == "hang":
                    time.sleep(.05)
            original(slot)
        loader.close = close
        return loader
    class Measurements(stage_b_measurements.Measurements):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=FakeOOM, is_initialized=lambda: False))
    stage_b.FakeLoader = factory
    stage_b_measurements.Measurements = Measurements
    def broken(*args):
        raise RuntimeError("synthetic-secret")
    if cleanup == "report_failure":
        stage_b_child.asdict = broken
    elif cleanup == "publication_failure":
        stage_b_child.write_report = broken
    sys.argv = [sys.argv[0], config, name, scenario]
    return stage_b_child.main()


if __name__ == "__main__":
    raise SystemExit(main())
