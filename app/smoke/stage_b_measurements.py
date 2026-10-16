"""Stage B 計測。Fakeではnative importもCUDA呼出しも行わない。"""

import ctypes
import json
import os
import time


UNKNOWN = "UNKNOWN"
EVENTS = (
    "before_cuda_init", "after_cuda_init", "before_base_load", "before_base_transfer",
    "after_base_transfer", "before_dtype_conversion", "after_dtype_conversion", "after_base_load",
    "before_tokenizer_load", "after_tokenizer_load", "before_codec_load",
    "before_codec_dummy_encode", "after_codec_dummy_encode", "after_codec_load", "ready",
    "before_cleanup", "after_cleanup", "failure", "physical_return",
)
GPU_FIELDS = ("total", "free", "used")
TORCH_FIELDS = ("allocated", "reserved", "peak_allocated", "peak_reserved")


class NvmlReader:
    """明示DLLのGPU全体値。CUDA ordinalとの同一性は推定しない。"""
    def __init__(self, path, index):
        self.library = ctypes.WinDLL(path)
        self.index = index
        self.active = False
        self.handle = ctypes.c_void_p()
        for name, args in {
            "nvmlInit_v2": [], "nvmlShutdown": [],
            "nvmlDeviceGetHandleByIndex_v2": [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
            "nvmlDeviceGetMemoryInfo": [ctypes.c_void_p, ctypes.c_void_p],
        }.items():
            function = getattr(self.library, name)
            function.argtypes, function.restype = args, ctypes.c_int
        if self.library.nvmlInit_v2() != 0:
            raise RuntimeError("NVML unavailable")
        self.active = True
        if self.library.nvmlDeviceGetHandleByIndex_v2(index, ctypes.byref(self.handle)) != 0:
            self.close()
            raise RuntimeError("NVML device unavailable")

    def read(self):
        class Memory(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in GPU_FIELDS]
        value = Memory()
        if self.library.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(value)) != 0:
            raise RuntimeError("NVML memory unknown")
        return {name: getattr(value, name) for name in GPU_FIELDS}

    def close(self):
        if self.active:
            self.library.nvmlShutdown()
            self.active = False


class Measurements:
    def __init__(self, *, device, mode, journal=None, gpu=None, dtype=UNKNOWN):
        self.device, self.mode, self.journal = device, mode, journal
        self.gpu, self.torch = gpu, None
        self.dtype = dtype
        self.records = []
        self.valid = True

    def __call__(self, event):
        # Observation failure must never interrupt resource cleanup.
        try:
            if event not in EVENTS:
                raise ValueError("unknown measurement event")
            record = dict(event=event, mode=self.mode, monotonic_ns=time.monotonic_ns(),
                cuda_device=self.device, dtype=self.dtype, nvml_index=int(self.device.split(":")[1]),
                device_mapping=UNKNOWN, cuda_initialized=UNKNOWN,
                gpu_bytes={name: UNKNOWN for name in GPU_FIELDS},
                torch_bytes={name: UNKNOWN for name in TORCH_FIELDS})
            if self.gpu is not None:
                try:
                    record["gpu_bytes"] = self.gpu.read()
                except Exception:
                    pass
            if self.torch is not None:
                try:
                    cuda = self.torch.cuda
                    record["cuda_initialized"] = bool(cuda.is_initialized())
                    if record["cuda_initialized"]:
                        for name, method in zip(TORCH_FIELDS, ("memory_allocated", "memory_reserved",
                                "max_memory_allocated", "max_memory_reserved")):
                            try:
                                record["torch_bytes"][name] = int(getattr(cuda, method)(self.device))
                            except Exception:
                                pass
                except Exception:
                    pass
            self.records.append(record)
            if self.journal is not None:
                with self.journal.open("a", encoding="utf-8") as file:
                    file.write(json.dumps(record) + "\n")
                    file.flush()
                    os.fsync(file.fileno())
        except Exception:
            self.valid = False


def read_measurements(path):
    """native crashの途中行は成功証拠にしない。本文等を親reportへ流さない。"""
    if not path.exists():
        return []
    if path.stat().st_size > 64 * 1024:
        return []
    result = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            value = json.loads(line)
            if (set(value) != {"event", "mode", "monotonic_ns", "cuda_device", "dtype", "nvml_index",
                    "device_mapping", "cuda_initialized", "gpu_bytes", "torch_bytes"}
                    or value["event"] not in EVENTS or value["mode"] not in {"fake", "real"}
                    or value["dtype"] not in {"bf16", "fp32", UNKNOWN}
                    or value["device_mapping"] != UNKNOWN
                    or value["cuda_initialized"] not in (True, False, UNKNOWN)
                    or type(value["monotonic_ns"]) is not int or type(value["nvml_index"]) is not int
                    or value["cuda_device"] != "cuda:" + str(value["nvml_index"])):
                return []
            for key, fields in (("gpu_bytes", GPU_FIELDS), ("torch_bytes", TORCH_FIELDS)):
                if set(value[key]) != set(fields) or any(v != UNKNOWN and
                        (type(v) is not int or v < 0) for v in value[key].values()):
                    return []
            result.append(value)
    except (OSError, ValueError, TypeError):
        return result  # Retain complete, already validated records only.
    return result
