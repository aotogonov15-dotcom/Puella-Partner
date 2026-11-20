"""Exercise the structured format with the existing offline Responses decoder."""
import json

import pytest

from app.llm.offline import synthetic_events
from app.llm.responses import LLMFailure, ResponseDecoder
from app.llm.structured_reply import Projection, project_reply, text_format
from app.s1.model import MAX_TEXT_BYTES


def envelope(*segments):
    return json.dumps({"segments": [{"kind": kind, "text": text} for kind, text in segments]},
                      ensure_ascii=False, separators=(",", ":"))


def replay(events):
    decoder = ResponseDecoder(single_document=True)
    preview = []
    for event in events:
        decoded = decoder.feed(event)
        if decoded is None:
            continue
        kind, text = decoded
        if kind == "delta":
            preview.append(text)
        elif kind == "final":
            return project_reply(text, preview="".join(preview) if preview else None)
    return None


def test_candidate_schema_enumerates_the_same_roles():
    schema = text_format()["format"]
    assert schema["type"] == "json_schema" and schema["strict"] is True
    root = schema["schema"]
    item = root["properties"]["segments"]["items"]
    assert root["additionalProperties"] is item["additionalProperties"] is False
    assert root["required"] == ["segments"] and item["required"] == ["kind", "text"]
    assert item["properties"]["kind"]["enum"] == ["speech", "narration", "quote"]


def test_complete_projection_keeps_all_wording_and_uses_only_self_speech_in_order():
    raw = envelope(("speech", "承知しました。"),
                   ("narration", "\n手元の帳簿を開く。\n"),
                   ("quote", "閉館です。"),
                   ("speech", "わたしは出口へ向かいます。"))
    expected = Projection(
        "「承知しました。」\n手元の帳簿を開く。\n『閉館です。』「わたしは出口へ向かいます。」",
        ("承知しました。", "わたしは出口へ向かいます。"),
    )
    events = list(synthetic_events(raw, step=1))
    assert replay(events[:-1]) is None
    assert replay(events) == expected
    assert replay([events[0], events[-1]]) == expected


def test_narration_and_quote_only_are_valid_and_silent():
    raw = envelope(("narration", "廊下から鈴の音が聞こえた。"),
                   ("quote", "左の棚をご覧ください。"))
    assert project_reply(raw) == Projection("廊下から鈴の音が聞こえた。『左の棚をご覧ください。』", ())


@pytest.mark.parametrize("kind,copy_quote,passed", [
    ("speech", False, True),
    ("narration", False, False),
    ("speech", True, False),
], ids=["distinct-roles", "missing-required-speech", "quote-repeated-in-speech"])
def test_fixed_acceptance_also_checks_required_speech_and_exclusive_quote_role(kind, copy_quote, passed):
    spoken = "風が心地よいです。"
    quoted = "建物は閉館しました。"
    reply = project_reply(envelope((kind, spoken + quoted if copy_quote else spoken), ("quote", quoted)))
    # These conditions belong to the fixed scenario. Ordinary replies may be silent.
    meets_scenario = (any(spoken in part for part in reply.speech) and f"『{quoted}』" in reply.text
                      and reply.text.count(quoted) == 1)
    assert meets_scenario is passed


def test_delta_replacement_projects_final_text_but_silences_the_turn():
    draft = envelope(("speech", "暫定の台詞。"))
    canonical = envelope(("speech", "完成した別の台詞。"), ("narration", "うなずく。"))
    events = list(synthetic_events(draft, step=1))
    events[-1]["response"]["output"][0]["content"][0]["text"] = canonical
    assert replay(events) == Projection("「完成した別の台詞。」うなずく。", ())


def test_one_assistant_document_can_follow_reasoning_metadata():
    body = envelope(("speech", "お待たせしました。"))
    events = list(synthetic_events(body, step=3))
    for event in events[1:-1]:
        event["output_index"] = 1
    events[-1]["response"]["output"].insert(0, {"id": "reasoning_1", "type": "reasoning"})
    final = events[-1]
    item = final["response"]["output"][1]
    events.insert(1, {"type": "response.output_item.added", "output_index": 1,
                      "item": {**item, "status": "in_progress", "content": []}})
    events.insert(-1, {"type": "response.output_text.done", "output_index": 1, "content_index": 0,
                       "item_id": item["id"], "text": body})
    events.insert(-1, {"type": "response.output_item.done", "output_index": 1, "item": item})
    for seq, event in enumerate(events):
        event["sequence_number"] = seq
    assert replay(events) == Projection("「お待たせしました。」", ("お待たせしました。",))


def test_completed_assistant_cannot_reuse_reasoning_item_position_and_identity():
    body = envelope(("speech", "一致しない出力項目。"))
    events = list(synthetic_events(body))
    created, final = events[0], events[-1]
    item_id = final["response"]["output"][0]["id"]
    observed = {"type": "response.output_item.done", "output_index": 0, "sequence_number": 1,
                "item": {"id": item_id, "type": "reasoning", "status": "completed", "summary": []}}
    with pytest.raises(LLMFailure, match="^invalid_response$"):
        replay([created, observed, final])


@pytest.mark.parametrize("raw", [
    "",
    "[]",
    '{"segments":[]}',
    '{"segments":[{"kind":"speaker","text":"x"}]}',
    '{"segments":[{"kind":"speech"}]}',
    '{"segments":[{"kind":"speech","text":123}]}',
    '{"segments":[{"kind":"speech","text":"x","sound":"yes"}]}',
    '{"segments":[],"extra":1}',
    '{"segments":[],"segments":[{"kind":"speech","text":"x"}]}',
    '{"segments":[{"kind":"quote","kind":"speech","text":"x"}]}',
    '{"segments":[{"kind":"speech","text":"x"}]} trailing',
    envelope(("speech", "先頭は正常です。"), ("quote", "後半が『不明』です。")),
    envelope(("speech", "あれは『引用』でした。")),
    envelope(("narration", "「発話と区別できません。」")),
    envelope(("narration", "「"), ("speech", "台詞です。")),
    envelope(("quote", "」"), ("speech", "台詞です。")),
    envelope(("speech", "  ")),
    envelope(("speech", "\x00")),
    json.dumps({"segments": [{"kind": "speech", "text": "\ud800"}]}),
], ids=["empty", "wrong-root", "empty-list", "unknown-role", "missing-text", "wrong-text-type", "extra-item-key",
        "extra-root-key", "duplicate-root-key", "duplicate-role", "trailing",
        "bad-tail-silences-prefix", "ambiguous-speech", "narration-cannot-render-as-speech",
        "narration-cannot-open-a-role", "quote-cannot-close-a-role", "blank", "nul", "surrogate"])
def test_invalid_document_has_no_projection(raw):
    with pytest.raises(LLMFailure, match="^invalid_response$"):
        project_reply(raw)


def test_existing_byte_ceiling_is_enforced_with_multibyte_text():
    overhead = len(envelope(("speech", "")).encode("utf-8"))
    multibyte, ascii_tail = divmod(MAX_TEXT_BYTES - overhead, 3)
    speech = "声" * multibyte + "x" * ascii_tail
    assert len(envelope(("speech", speech)).encode("utf-8")) == MAX_TEXT_BYTES
    assert project_reply(envelope(("speech", speech))).speech == (speech,)
    with pytest.raises(LLMFailure, match="^output_limit$"):
        project_reply(envelope(("speech", speech + "x")))
