"""Request budget and initial persona digest on the ordinary GUI path."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3

import pytest

from app.llm.http_offline import SyntheticBackend
from app.llm.responses import MAX_PERSONA_BYTES
from app.llm.structured_reply import GUIDANCE, STRUCTURED_INPUT_BYTES, text_format
from app.normal.controller import DIALOGUE_FORMAT_GUIDANCE
from app.s1.model import digest
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s31_structured_reply_probe import envelope


@pytest.mark.parametrize("overage", [0, 1], ids=["exact-budget", "one-byte-over"])
@pytest.mark.parametrize("structured", [False, True], ids=["plain", "structured"])
def test_dialogue_format_counts_toward_input_budget_and_saved_persona(qapp, gui, overage, structured):
    generations, backend_requests, accepted = [], [], []
    reply = "合成の描写。「合成の台詞です。」"
    raw = envelope(("narration", "合成の描写。"), ("speech", "合成の台詞です。")) if structured else reply
    backend = SyntheticBackend(raw, delay=0)

    def connect(request, _control):
        backend_requests.append(request)
        return backend

    controller, window = gui(mode="http-offline", backend_factory=connect)
    generate = controller.generation_factory

    def observe_generation(request):
        generations.append(request)
        return generate(request)

    controller.generation_factory = observe_generation
    controller.accepted.connect(accepted.append)
    profile = controller.catalog.get(controller.selected_character_id).build_instructions()
    expected_persona = profile + (GUIDANCE if structured else DIALOGUE_FORMAT_GUIDANCE)
    limit = 2048 if structured else 1024
    settings = replace(controller.llm_settings, max_input_bytes=limit)
    assert controller.apply_preferences(replace(controller.preferences, llm=settings, structured_reply=structured))

    prefix = "S31合成🙂"
    schema_bytes = STRUCTURED_INPUT_BYTES if structured else 0
    fill_bytes = limit + overage - len((expected_persona + prefix).encode("utf-8")) - schema_bytes
    assert fill_bytes > 0
    user = prefix + "x" * fill_bytes
    assert len((profile + user).encode("utf-8")) <= limit
    window.editor.setPlainText(user)
    assert window.send_button.isEnabled()
    window.send_button.click()
    wait(qapp, controller.idle_boundary)

    target = controller.storage.target.database.as_uri()
    with closing(sqlite3.connect(target + "?mode=ro", uri=True)) as db:
        saved = db.execute("SELECT status, user_text, assistant_text, persona_sha256 FROM turns").fetchall()

    if overage:
        assert not generations and not backend_requests and not backend.streams
        assert not accepted and not saved and not controller.snapshot.turns
        assert controller.session_requests_used == 0 and not controller.usage_ledger.records
        assert "未受付" in controller.message and window.editor.toPlainText() == user
        return

    assert generations == backend_requests and len(generations) == 1
    assert generations[0].persona == expected_persona and generations[0].history == ()
    assert accepted == [user] and window.editor.toPlainText() == ""
    wire = b"".join(backend.streams[0].writes)
    payload = json.loads(wire.split(b"\r\n\r\n", 1)[1])
    assert payload["instructions"] == expected_persona
    if structured:
        assert payload["text"] == text_format()
    else:
        assert "text" not in payload
        assert "台詞内に「」や『』は置かない" in payload["instructions"]
        assert "どの括弧も入れ子にせず、語句の強調にも使わない" in payload["instructions"]
        assert "台詞を閉じてから、外側の独立した『…』" in payload["instructions"]
        assert "台詞を続けるときは新しい「…」" in payload["instructions"]
    assert payload["input"] == [{"role": "user", "content": user}]
    assert saved == [("SUCCEEDED", user, reply, digest(payload["instructions"]))]


def test_fake_mode_checks_persona_limit_with_dialogue_format(qapp, gui):
    controller, window = gui(mode="fake")
    base_profile = controller.catalog.get(controller.selected_character_id)
    profile = replace(base_profile, detailed_prompt="x")
    used = len((profile.build_instructions() + DIALOGUE_FORMAT_GUIDANCE).encode("utf-8"))
    profile = replace(profile, detailed_prompt="x" * (MAX_PERSONA_BYTES - used + 2))
    persona = profile.build_instructions()
    assert len(persona.encode("utf-8")) < MAX_PERSONA_BYTES
    assert len((persona + DIALOGUE_FORMAT_GUIDANCE).encode("utf-8")) == MAX_PERSONA_BYTES + 1
    assert controller.save_character(profile)

    generation_calls = []
    generate = controller.generation_factory

    def observe_generation(request):
        generation_calls.append(request)
        return generate(request)

    controller.generation_factory = observe_generation
    user = "上限の合成入力"
    window.editor.setPlainText(user)
    assert window.send_button.isEnabled()
    window.send_button.click()
    wait(qapp, controller.idle_boundary)

    assert not generation_calls and not controller.snapshot.turns
    assert "未受付" in controller.message and window.editor.toPlainText() == user
