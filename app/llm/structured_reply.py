"""The fixed Responses schema and complete-reply projection for S31."""
from dataclasses import dataclass
import json

from app.s1.model import MAX_TEXT_BYTES


SEGMENT_KINDS = ("speech", "narration", "quote")
_FORMAT = {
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
_TEXT_FORMAT = json.dumps({"format": _FORMAT}, sort_keys=True, separators=(",", ":"))
STRUCTURED_INPUT_BYTES = len(',"text":' + _TEXT_FORMAT)
GUIDANCE = (
    "\n\n【構造化返答】"
    "キャラクター設定・記憶・会話文脈に従い、読まれる順にsegmentsへ書いてください。"
    "speechは本人が今声に出す台詞、narrationは描写・動作・心の声、quoteは他者の発話や引用です。"
    "他者の言葉はspeechの外の独立したquoteに置き、その後の本人の台詞は新しいspeechにしてください。"
    "表示用の「」や『』はアプリが付けるため、どのtextにも書かないでください。"
)
_DISPLAY_SPACES = str.maketrans({"\r": "\n", "\u2028": "\n", "\u2029": "\n", "\xa0": " "})
_RESERVED_MARKS = frozenset("「」『』\ufdd0\ufdd1\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def text_format():
    return json.loads(_TEXT_FORMAT)


def has_fixed_format(value):
    # JSON comparison keeps bool and int distinct at the wire boundary.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) == _TEXT_FORMAT


@dataclass(frozen=True)
class Projection:
    text: str
    speech: tuple[str, ...]


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate_json_key")
    return fields


def project_reply(canonical, *, preview=None, maximum=MAX_TEXT_BYTES):
    """Project one complete JSON body. Incomplete or invalid JSON yields no projection."""
    from .responses import LLMFailure, text_bytes

    text_bytes(canonical, maximum=maximum, nonempty=True)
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
        text_bytes(text, maximum=maximum, nonempty=True)
        # Only the renderer may produce role delimiters. Otherwise narration
        # could look identical to a spoken line, including after a history reload.
        if not text.strip() or not _RESERVED_MARKS.isdisjoint(text):
            raise LLMFailure("invalid_response")
        text = text.replace("\r\n", "\n").translate(_DISPLAY_SPACES)
        if kind == "speech":
            display.append("「" + text + "」")
            speech.append(text)
        elif kind == "quote":
            display.append("『" + text + "』")
        else:
            display.append(text)

    full_text = "".join(display)
    text_bytes(full_text, maximum=maximum, nonempty=True)
    # The canonical text still survives if provisional and final bodies differ.
    return Projection(full_text, tuple(speech) if preview is None or preview == canonical else ())
