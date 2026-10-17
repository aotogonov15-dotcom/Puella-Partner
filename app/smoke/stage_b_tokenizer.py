"""固定Stage B snapshotの公開fast-tokenizer API binding。import時はstdlibのみ。"""

from importlib import import_module
import json
from pathlib import Path

from app.smoke.paths import IsolationError


class LocalFastTokenizer:
    """AutoTokenizerのmodel dispatchを使わず、既存upstream wrapperを構築する。

    呼出し元のLoadPlanが固定4資産のidentity/hashを検証済みであることが前提。
    class/形式が変わったsnapshotを自動推測せず拒否し、依存更新時の再審査を要求する。
    registry/import guard、package availability、依存sourceは変更しない。
    """
    def __init__(self, wrapper, *, importer=import_module):
        self.wrapper = wrapper
        self.importer = importer

    def from_pretrained(self, path, *, add_bos=True, local_files_only=True):
        snapshot = Path(path)
        if not snapshot.is_absolute() or local_files_only is not True or type(add_bos) is not bool:
            raise IsolationError("local fast tokenizer selection required")
        config = json.loads((snapshot / "tokenizer_config.json").read_text(encoding="utf-8"))
        if (type(config) is not dict or config.get("tokenizer_class") != "PreTrainedTokenizerFast"
                or {"auto_map", "tokenizer_file", "vocab_file", "gguf_file", "from_slow",
                    "__slow_tokenizer", "tokenizer_object"}.intersection(config)
                or not (snapshot / "tokenizer.json").is_file()):
            raise IsolationError("unsupported Stage B tokenizer format")
        # This is the class already declared by the pinned snapshot, not an
        # availability workaround. Keep this import in the tokenizer load slot.
        tokenizer = self.importer("transformers").PreTrainedTokenizerFast.from_pretrained(
            str(snapshot), local_files_only=True, trust_remote_code=False, token=False)
        if tokenizer.is_fast is not True:
            raise IsolationError("fast tokenizer required")
        # Reuse upstream BOS/pad validation and right-padding without invoking
        # its generic AutoTokenizer.from_pretrained factory.
        return self.wrapper(tokenizer=tokenizer, add_bos=add_bos)
