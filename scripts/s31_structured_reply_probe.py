"""Offline-only candidate for S31. The application does not import this module."""
from dataclasses import dataclass
import json

from app.llm.responses import LLMFailure, text_bytes
from app.s1.model import MAX_TEXT_BYTES


SEGMENT_KINDS = ("speech", "narration", "quote")
RESPONSE_FORMAT = {
    "type": "json_schema",
    "name": "character_reply",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["segments"],
        "properties": {
            "segments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["kind", "text"],
                    "properties": {
                        "kind": {"type": "string", "enum": list(SEGMENT_KINDS)},
                        "text": {"type": "string"},
                    },
                },
            },
        },
    },
}


@dataclass(frozen=True)
class Projection:
    text: str
    speech: tuple[str, ...]


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise LLMFailure("invalid_response")
    return fields


def project_reply(canonical, *, preview=None):
    """Project one complete JSON body. Incomplete or invalid JSON yields no projection."""
    text_bytes(canonical, maximum=MAX_TEXT_BYTES, nonempty=True)
    try:
        reply = json.loads(canonical, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise LLMFailure("invalid_response") from None
    if type(reply) is not dict or set(reply) != {"segments"}:
        raise LLMFailure("invalid_response")
    segments = reply["segments"]
    if type(segments) is not list or not segments:
        raise LLMFailure("invalid_response")

    display, speech = [], []
    for segment in segments:
        if type(segment) is not dict or set(segment) != {"kind", "text"}:
            raise LLMFailure("invalid_response")
        kind, text = segment["kind"], segment["text"]
        if kind not in SEGMENT_KINDS:
            raise LLMFailure("invalid_response")
        text_bytes(text, maximum=MAX_TEXT_BYTES, nonempty=True)
        # Only the renderer may produce role delimiters. Otherwise narration
        # could look identical to a spoken line, including after a history reload.
        if not text.strip() or any(mark in text for mark in "「」『』"):
            raise LLMFailure("invalid_response")
        if kind == "speech":
            display.append("「" + text + "」")
            speech.append(text)
        elif kind == "quote":
            display.append("『" + text + "』")
        else:
            display.append(text)

    full_text = "".join(display)
    text_bytes(full_text, maximum=MAX_TEXT_BYTES, nonempty=True)
    # The canonical text still survives if provisional and final bodies differ.
    return Projection(full_text, tuple(speech) if preview is None or preview == canonical else ())
