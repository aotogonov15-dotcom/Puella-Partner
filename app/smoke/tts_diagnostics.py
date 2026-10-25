"""Fixed body-free supplemental diagnostic, never a protocol/authority receipt."""
from dataclasses import dataclass

WATERMARK_MARKER = '\nPUELLA_WATERMARK_ENCODED_V1\n'


@dataclass(frozen=True)
class WorkerDiagnostic:
    worker_generation: int
    event: str = 'watermark_encode_returned'


def scan_marker(prefix, text):
    """Finite prefix only: no stderr/body/path buffer or unbounded history."""
    count=0
    for char in text:
        if char==WATERMARK_MARKER[prefix]:
            prefix+=1
            if prefix==len(WATERMARK_MARKER):count+=1;prefix=0
        else:
            prefix=1 if char==WATERMARK_MARKER[0] else 0
    return prefix,count
