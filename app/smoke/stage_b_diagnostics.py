"""Stage Bの本文なし例外証拠。文字列化・file名・locals・traceback出力をしない。"""

import builtins


BOUNDARIES = frozenset({
    "UNKNOWN", "preflight", "offline_resolution", "make_loader", "dll_scope", "dependency_import",
    "cuda_init", "cuda_device", "codec_binding", "component_binding", "load_validation",
    "base_load", "tokenizer_load", "codec_load", "ready", "measurement",
    "base_cleanup", "tokenizer_cleanup", "codec_cleanup", "binder_cleanup",
    "native_scope_cleanup", "gpu_cleanup",
})
DEPENDENCIES = frozenset({"torch", "dill", "torchcodec", "huggingface_hub", "irodori_tts",
    "dacvae", "safetensors", "transformers", "tokenizers", "torchaudio", "ffmpeg", "nvml",
    "dill._dill", "torch.utils.data", "torch.utils.data.datapipes.datapipe", "torch.utils._import_utils",
    "torchcodec._core.ops", "safetensors.torch", "irodori_tts.config", "irodori_tts.model",
    "irodori_tts.tokenizer", "irodori_tts.codec"})
EVENTS = frozenset({"UNKNOWN", "open", "import", "os.listdir", "os.scandir", "os.mkdir", "os.remove",
    "os.rmdir", "os.chmod", "os.utime", "os.rename", "os.link", "os.symlink", "os.truncate",
    "network", "process", "registry"})
REASONS = frozenset({"UNKNOWN", "import", "file_boundary", "checkpoint", "asset_mutation", "directory_boundary",
                     "mutation_boundary", "external_effect", "device_path", "devnull_mode"})
TARGETS = frozenset({"UNKNOWN", "os.devnull", "device_path", "file", "directory", "module", "external"})
TYPE_NAMES = ("BaseException", "Exception", "SystemExit", "KeyboardInterrupt", "GeneratorExit",
    "RuntimeError", "ValueError", "TypeError", "AssertionError", "MemoryError", "ImportError",
    "ModuleNotFoundError", "OSError", "PermissionError", "FileNotFoundError", "FileExistsError",
    "NotADirectoryError", "IsADirectoryError", "TimeoutError", "NotImplementedError", "EOFError",
    "AttributeError", "KeyError", "IndexError", "StopIteration", "UnicodeError", "UnicodeDecodeError")
TYPES = {getattr(builtins, name): name for name in TYPE_NAMES}
EXCEPTION_TYPES = frozenset((*TYPE_NAMES, "GuardRefusal", "OutOfMemoryError", "OTHER", "UNKNOWN"))
MAX_CHAIN = 8
MAX_CLEANUP = 8
DIAGNOSTICS_VERSION = 2
IMPORT_DENYLIST = {
    "OPENAI": "openai", "SILENTCIPHER": "silentcipher",
    "VOICE_ENGINE": "irodori_tts.voice_engine", "INFERENCE_RUNTIME": "irodori_tts.inference_runtime",
    "WATERMARK": "irodori_tts.watermark", "FAKE_TORCH": "torch", "FAKE_TORCHAUDIO": "torchaudio",
    "FAKE_TORCHCODEC": "torchcodec", "FAKE_TRANSFORMERS": "transformers", "FAKE_IRODORI_TTS": "irodori_tts",
}
DENYLIST_IDS = frozenset({"UNKNOWN", *IMPORT_DENYLIST})
IMPORT_MATCHES = frozenset({"UNKNOWN", "exact", "submodule"})
GUARD_SOURCES = frozenset({"UNKNOWN", "meta_path", "audit", "guard_installation"})


def import_identity(module):
    """固定IDへの射影だけを返す。未知名やprivate suffixを保持しない。"""
    if type(module) is str:
        matches = [(identifier, name) for identifier, name in IMPORT_DENYLIST.items()
                   if module == name or module.startswith(name + ".")]
        if matches:
            identifier, name = max(matches, key=lambda item: len(item[1]))
            return identifier, "exact" if module == name else "submodule"
    return "UNKNOWN", "UNKNOWN"


class GuardRefusal(PermissionError):
    """固定拒否識別子だけ。生module名・pathを例外へ保持しない。"""
    def __init__(self, event, reason, target, *, module=None, source="UNKNOWN"):
        super().__init__("Stage B audit guard refused")
        self.guard_event, self.guard_reason, self.guard_target = event, reason, target
        self.guard_denylist_id, self.guard_match = import_identity(module) if event == "import" else ("UNKNOWN", "UNKNOWN")
        self.guard_source = source if type(source) is str and source in GUARD_SOURCES else "UNKNOWN"


def _code(value):
    return value if type(value) is int and -(2**31) <= value <= 0xffffffff else None


def _dependency(value):
    if type(value) is str:
        matches = [name for name in DEPENDENCIES if value == name or value.startswith(name + ".")]
        if matches:
            return max(matches, key=len)
    return None


def best_effort(callback, *args):
    """診断callbackは処理結果・残りのcleanupを制御しない。"""
    try:
        callback(*args)
    except BaseException:
        pass


def unavailable_diagnostic(boundary="UNKNOWN"):
    """例外には触れない固定fallback。境界も固定allowlistの値だけ。"""
    return dict(boundary=boundary if type(boundary) is str and boundary in BOUNDARIES else "UNKNOWN",
        dependency=None, exceptions=[dict(relation="root", parent=None, exception_type="UNKNOWN",
            module=None, origin_module=None, errno=None, winerror=None, audit_guard=None,
            context_suppressed=False)], chain_truncated=True)


def exception_diagnostic(error, boundary, dependency=None):
    try:
        return _exception_diagnostic(error, boundary, dependency)
    except BaseException:
        # Do not retry properties, stringify the error, or inspect the new error.
        return unavailable_diagnostic(boundary)


def _exception_diagnostic(error, boundary, dependency=None):
    nodes, seen = [], set()
    truncated = False

    def visit(current, relation, parent):
        nonlocal truncated
        if id(current) in seen or len(nodes) == MAX_CHAIN:
            truncated = True
            return
        seen.add(id(current))
        cls = type(current)
        name = TYPES.get(cls, "OTHER")
        if cls is GuardRefusal:
            name = "GuardRefusal"
        elif (cls.__module__, cls.__name__) == ("torch", "OutOfMemoryError"):
            name = "OutOfMemoryError"
        origin = None
        tb = current.__traceback__
        # Only fixed dependency identifiers are copied. No path, line text or locals.
        while tb is not None:
            origin = _dependency(tb.tb_frame.f_globals.get("__name__")) or origin
            tb = tb.tb_next
        module = _dependency(getattr(current, "name", None)) if isinstance(current, ImportError) else None
        guard = None
        if cls is GuardRefusal:
            guard = {key: value if type(value) is str and value in choices else "UNKNOWN"
                for key, value, choices in (("event", current.guard_event, EVENTS),
                    ("reason", current.guard_reason, REASONS), ("target", current.guard_target, TARGETS))}
            guard.update({key: value if type(value) is str and value in choices else "UNKNOWN"
                for key, value, choices in (("denylist_id", current.guard_denylist_id, DENYLIST_IDS),
                    ("match", current.guard_match, IMPORT_MATCHES), ("source", current.guard_source, GUARD_SOURCES))})
        index = len(nodes)
        nodes.append(dict(relation=relation, parent=parent, exception_type=name,
            module=module, origin_module=origin, errno=_code(getattr(current, "errno", None)),
            winerror=_code(getattr(current, "winerror", None)), audit_guard=guard,
            context_suppressed=bool(current.__suppress_context__)))
        for key in ("cause", "context"):
            linked = getattr(current, "__" + key + "__")
            if linked is not None:
                visit(linked, key, index)

    visit(error, "root", None)
    return dict(boundary=boundary, dependency=dependency, exceptions=nodes, chain_truncated=truncated)


class FailureDiagnostics:
    def __init__(self):
        self.boundary, self.dependency = "make_loader", None
        self.primary = None
        self.cleanup = []
        self.on_failure = lambda error: None
        self.on_progress = lambda: None

    def enter(self, boundary, dependency=None):
        if boundary not in BOUNDARIES or dependency is not None and dependency not in DEPENDENCIES:
            raise ValueError("unknown diagnostic boundary")
        self.boundary, self.dependency = boundary, dependency

    def remember(self, error):
        if self.primary is None:
            self.primary = unavailable_diagnostic(self.boundary)
            try:
                self.primary = exception_diagnostic(error, self.boundary, self.dependency)
            except BaseException:
                pass  # The fixed fallback is already retained, including on reentry.

    def cleanup_failure(self, boundary, error):
        if len(self.cleanup) < MAX_CLEANUP:
            index = len(self.cleanup)
            self.cleanup.append(unavailable_diagnostic(boundary))
            try:
                self.cleanup[index] = exception_diagnostic(error, boundary)
            except BaseException:
                pass

    def report(self):
        return dict(version=DIAGNOSTICS_VERSION, primary=self.primary, cleanup=self.cleanup.copy())


def valid_exception_diagnostic(value, *, version=DIAGNOSTICS_VERSION):
    if type(value) is not dict or set(value) != {"boundary", "dependency", "exceptions", "chain_truncated"}:
        return False
    if (value["boundary"] not in BOUNDARIES or value["dependency"] not in (None, *DEPENDENCIES)
            or type(value["chain_truncated"]) is not bool):
        return False
    nodes = value["exceptions"]
    if type(nodes) is not list or not 1 <= len(nodes) <= MAX_CHAIN:
        return False
    for index, node in enumerate(nodes):
        if type(node) is not dict or set(node) != {"relation", "parent", "exception_type", "module",
                "origin_module", "errno", "winerror", "audit_guard", "context_suppressed"}:
            return False
        if (node["relation"] not in (("root",) if index == 0 else ("cause", "context"))
                or (node["parent"] is not None if index == 0 else
                    type(node["parent"]) is not int or not 0 <= node["parent"] < index)
                or node["exception_type"] not in EXCEPTION_TYPES
                or node["module"] not in (None, *DEPENDENCIES) or node["origin_module"] not in (None, *DEPENDENCIES)
                or type(node["context_suppressed"]) is not bool):
            return False
        for key in ("errno", "winerror"):
            code = node[key]
            if code is not None and (type(code) is not int or _code(code) is None):
                return False
        guard = node["audit_guard"]
        if guard is not None:
            keys = {"event", "reason", "target"} | ({"denylist_id", "match", "source"} if version == 2 else set())
            if (type(guard) is not dict or set(guard) != keys
                    or guard["event"] not in EVENTS or guard["reason"] not in REASONS or guard["target"] not in TARGETS
                    or node["exception_type"] != "GuardRefusal"):
                return False
            if version == 2:
                if (guard["denylist_id"] not in DENYLIST_IDS or guard["match"] not in IMPORT_MATCHES
                        or guard["source"] not in GUARD_SOURCES
                        or (guard["denylist_id"] == "UNKNOWN") != (guard["match"] == "UNKNOWN")):
                    return False
                if guard["denylist_id"] != "UNKNOWN" and (guard["event"], guard["reason"], guard["target"]) != ("import", "import", "module"):
                    return False
        elif node["exception_type"] == "GuardRefusal":
            return False
    return True


def valid_diagnostics(value):
    try:
        return (type(value) is dict and set(value) == {"version", "primary", "cleanup"}
            and type(value["version"]) is int and value["version"] in (1, DIAGNOSTICS_VERSION)
            and (value["primary"] is None or valid_exception_diagnostic(value["primary"], version=value["version"]))
            and type(value["cleanup"]) is list and len(value["cleanup"]) <= MAX_CLEANUP
            and all(valid_exception_diagnostic(item, version=value["version"]) and item["boundary"].endswith("_cleanup") for item in value["cleanup"]))
    except (TypeError, ValueError):
        return False


def gpu_inventory_summary(record):
    """Saved observation only; never return stdout, device identity or authority.

    An exit-zero record is not GPU readiness or proof of native dependency pins.
    Unknown fields (including paths/digests) are deliberately not traversed.
    """
    result = dict(status="UNKNOWN", exit_code="UNKNOWN", returned=False,
                  error="UNKNOWN")
    if type(record) is not dict:
        return result
    returned = record.get("returned") is True
    code = record.get("exit_code")
    stdout = record.get("stdout")
    result["returned"] = returned
    if type(code) is int and code in {0, 2, 3, 4, 6, 8, 9, 10, 12, 13, 14, 15, 255}:
        result["exit_code"] = code
    if (type(stdout) is str and len(stdout) <= 1024
            and stdout.strip() == "Failed to initialize NVML: Unknown Error"):
        result["error"] = "NVML_UNKNOWN_ERROR"
    if returned and type(code) is int and 0 <= code <= 0xFFFFFFFF:
        if code:
            result["status"] = "FAILED"
        elif result["error"] == "UNKNOWN":
            result["status"] = "EXIT_ZERO"
    return result


def copy_manifest_summary(record):
    """Count recorded metadata, without exposing or authenticating file pins."""
    unknown = dict(recorded_files="UNKNOWN", recorded_bytes="UNKNOWN")
    if type(record) is not dict:
        return unknown
    files = record.get("files")
    if type(files) is not list or len(files) > 25:
        return unknown
    total = 0
    for item in files:
        if type(item) is not dict:
            return unknown
        size = item.get("size")
        if type(size) is not int or not 0 <= size <= 2**40:
            return unknown
        total += size
        if total > 2**40:
            return unknown
    return dict(recorded_files=len(files), recorded_bytes=total)
