"""Structured Responses through ordinary Qt, isolated SQLite, mocked HTTP and Fake audio."""
from contextlib import closing
import json
import sqlite3

import pytest

from app.llm.offline import synthetic_events
from app.llm.structured_reply import GUIDANCE, text_format
from app.normal.controller import _SyntheticRegistry
from app.normal.session_runtime import SessionRuntime
from app.s1.fake import GenerationEvent
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s31_dialogue_gui import (SplitBackend, fake_voice, finish_audio, rows, select, select_reply_format, send,
                                   start, sub_and_main)
from test_s31_structured_reply_probe import envelope


def wire_payload(backend):
    headers, body = b"".join(backend.streams[0].writes).split(b"\r\n\r\n", 1)
    assert headers.startswith(b"POST /v1/responses ")
    return json.loads(body)


def test_structure_waits_for_complete_document_then_displays_saves_and_speaks(qapp, gui, fake_voice):
    synth, player = fake_voice
    raw = envelope(("speech", "承知しました。"), ("narration", "\r\n帳簿を開く。\u2028"),
                   ("quote", "閉館は午後\xa0五時。"), ("speech", "わたしは出口へ向かいます。"))
    rendered = "「承知しました。」\n帳簿を開く。\n『閉館は午後 五時。』「わたしは出口へ向かいます。」"
    backend = SplitBackend(raw, pause_after=len(raw))
    gui.releases.append(backend.release)
    c, w = start(qapp, gui, lambda *_: backend, structured=True)
    send(w, "構造化合成入力")
    wait(qapp, backend.waiting.is_set)
    assert c.partial == "" and "帳簿を開く" not in w.history.toPlainText()
    assert not synth.generated and not player.started
    assert rows(c, c.snapshot.selected) == [("PENDING", "構造化合成入力", None)]
    backend.release.set()
    wait(qapp, c.idle_boundary)
    finish_audio(qapp, c, player)
    assert rows(c, c.snapshot.selected) == [("SUCCEEDED", "構造化合成入力", rendered)]
    assert w.history.toPlainText() == "あなた [保存済み]\n構造化合成入力\n\nキャラクター\n" + rendered
    assert [text for text, _ in synth.generated] == ["承知しました。", "わたしは出口へ向かいます。"]
    assert len(player.started) == 2 and not list(c.storage.target.root.rglob("*.wav"))
    payload = wire_payload(backend)
    assert payload["text"] == text_format() and payload["stream"] and not payload["store"]
    assert payload["instructions"].endswith(GUIDANCE) and not payload["tools"]
    assert backend.streams[0].closed and not c.api_enabled


@pytest.mark.parametrize("case,reason", [
    ("invalid_tail", "provider_result_invalid"),
    ("multi_content", "provider_result_invalid"),
    ("multi_message", "provider_result_invalid"),
    ("incomplete", "provider_incomplete"),
    ("refusal", "provider_error"),
    ("refusal_done", "provider_error"),
    ("conflicting_done", "provider_result_invalid"),
])
def test_rejected_documents_leave_body_free_failure_and_no_speech(qapp, gui, fake_voice, monkeypatch, case, reason):
    synth, player = fake_voice
    raw = envelope(("speech", "原応答の表示禁止。"), ("narration", "描写です。"))
    if case == "invalid_tail":
        raw = envelope(("speech", "原応答の表示禁止。"), ("narration", "「発話と区別できない」"))

    def events(text, **kwargs):
        received = list(synthetic_events(text, **kwargs))
        last = received[-1]
        output = last["response"]["output"]
        if case == "multi_content":
            item = output[0]
            item["content"].append({**item["content"][0], "text": ""})
        elif case == "multi_message":
            output.append({**output[0], "id": "second_empty_message", "content": []})
        elif case == "incomplete":
            last["type"] = "response.incomplete"
            last["response"]["status"] = "incomplete"
        elif case == "refusal":
            output[0]["content"] = [{"type": "refusal", "refusal": "原応答の表示禁止。"}]
        elif case in ("refusal_done", "conflicting_done"):
            part = ({"type": "refusal", "refusal": "原応答の表示禁止。"} if case == "refusal_done"
                    else {"type": "output_text", "text": envelope(("speech", "違う完了結果。"))})
            received.insert(-1, {"type": "response.output_item.done", "output_index": 0,
                                 "sequence_number": last["sequence_number"],
                                 "item": {**output[0], "content": [part]}})
            last["sequence_number"] += 1
        return received

    monkeypatch.setattr("test_s31_dialogue_gui.synthetic_events", events)
    backend = SplitBackend(raw)
    c, w = start(qapp, gui, lambda *_: backend, structured=True)
    send(w, "失敗の合成入力")
    wait(qapp, c.idle_boundary)
    finish_audio(qapp, c, player)
    assert rows(c, c.snapshot.selected) == [("FAILED", "失敗の合成入力", None)]
    assert c.snapshot.history == () and c.unsaved_text is None
    with closing(sqlite3.connect(c.storage.target.database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT reason_code FROM turns").fetchall() == [(reason,)]
    assert "原応答の表示禁止" not in w.history.toPlainText() + w.status.text() + w.unsaved.toPlainText()
    assert b"segments" not in c.storage.target.database.read_bytes()
    assert all("原応答の表示禁止" not in path.read_text(encoding="utf-8")
               for path in (c.storage.target.root / "usage").glob("*.json"))
    assert not synth.generated and not player.started and backend.streams[0].closed


def test_replaced_document_saves_canonical_words_without_releasing_audio(qapp, gui, fake_voice):
    synth, player = fake_voice
    raw = envelope(("speech", "暫定原文。"))
    backend = SplitBackend(raw, canonical=envelope(("speech", "確定の発話。")))
    c, w = start(qapp, gui, lambda *_: backend, structured=True)
    send(w, "差し替え試験")
    wait(qapp, c.idle_boundary)
    assert rows(c, c.snapshot.selected) == [("SUCCEEDED", "差し替え試験", "「確定の発話。」")]
    assert "「確定の発話。」" in w.history.toPlainText() and "暫定原文" not in w.history.toPlainText()
    assert not synth.generated and not player.started


def test_chunk_limit_silences_only_current_structured_reply(qapp, gui, fake_voice):
    synth, player = fake_voice
    too_long = "a" + "\u0301" * 100
    bodies = iter((envelope(("speech", "冒頭の発話。"), ("speech", too_long)),
                   envelope(("speech", "次の台詞。"))))
    c, w = start(qapp, gui, lambda *_: SplitBackend(next(bodies)), structured=True)
    send(w, "上限の試験")
    wait(qapp, c.idle_boundary)
    finish_audio(qapp, c, player)
    assert rows(c, c.snapshot.selected) == [("SUCCEEDED", "上限の試験", "「冒頭の発話。」" + "「" + too_long + "」")]
    assert not synth.generated and not player.started and not c.audio_cleanup_unconfirmed
    assert "音声抽出に失敗しました" in c.audio_message
    send(w, "次の試験")
    wait(qapp, c.idle_boundary)
    finish_audio(qapp, c, player)
    assert [text for text, _ in synth.generated] == ["次の台詞。"] and len(player.started) == 1


def test_switch_during_raw_stream_ignores_late_typed_result(qapp, gui, fake_voice, monkeypatch):
    synth, player = fake_voice
    old = envelope(("speech", "古い返答です。"))
    new = envelope(("quote", "引用だけです。"), ("speech", "新しい返答です。"))
    requests, backends = [], []

    def backend(request, _):
        raw = old if request.user == "main" else new
        b = SplitBackend(raw, pause_after=len(raw))
        requests.append(request)
        backends.append(b)
        gui.releases.append(b.release)
        return b

    c, w = start(qapp, gui, backend, structured=True)
    main, sub = sub_and_main(qapp, c, w, monkeypatch)
    send(w, "main")
    wait(qapp, lambda: backends and backends[0].waiting.is_set())
    old_worker = c.active.worker
    assert c.partial == "" and not synth.generated
    w.conversation_box.setCurrentIndex(w.conversation_box.findData(sub))
    wait(qapp, lambda: c.active and c.active.cancelled)
    assert c.snapshot.selected == main
    late = GenerationEvent(requests[0].generation, "final", "「後着の旧返答。」", speech=("後着の旧返答。",))
    old_worker.events.put(late)
    backends[0].release.set()
    wait(qapp, lambda: c.idle_boundary() and c.snapshot.selected == sub)
    assert old_worker.physically_finished and backends[0].streams[0].closed
    assert rows(c, main) == [("CANCELLED", "main", None)]
    send(w, "sub")
    wait(qapp, lambda: len(backends) == 2 and backends[1].waiting.is_set())
    c.active.worker.events.put(late)
    c.audio.complete_speech(requests[0].generation, late.speech)
    backends[1].release.set()
    wait(qapp, c.idle_boundary)
    finish_audio(qapp, c, player)
    assert requests[1].history == ()
    assert rows(c, sub) == [("SUCCEEDED", "sub", "『引用だけです。』「新しい返答です。」")]
    assert "旧返答" not in w.history.toPlainText()
    assert [text for text, _ in synth.generated] == ["新しい返答です。"]


def test_switch_and_close_preserve_validated_wav_until_player_returns(qapp, gui, fake_voice, monkeypatch):
    _, player = fake_voice
    c, w = start(qapp, gui, lambda *_: SplitBackend(envelope(("speech", "確定した発話です。"))),
                 structured=True)
    main, sub = sub_and_main(qapp, c, w, monkeypatch)
    send(w, "合成再生")
    wait(qapp, lambda: c.idle_boundary() and player.active is not None)
    player.auto_release = False
    wav = player.paths[-1]
    select(qapp, c, w, sub)
    assert player.stop_calls and wav.is_file() and "確定した発話" not in w.history.toPlainText()
    w.close_button.click()
    wait(qapp, lambda: c.closing and c.shutdown_unconfirmed)
    assert wav.is_file() and c.state != "closed"
    player.release()
    wait(qapp, lambda: c.state == "closed")
    assert c.audio.physically_closed and c.storage.physically_closed and not wav.exists()
    assert rows(c, main) == [("SUCCEEDED", "合成再生", "「確定した発話です。」")]


def test_format_can_change_around_existing_history_with_mocked_paid_gate(qapp, gui):
    seen = []

    def mock_backend(request, _):
        backend = SplitBackend(envelope(("speech", "構造化の返答。")) if request.structured_reply else "「既存形式。」")
        seen.append((request, backend))
        return backend

    c, w = gui(mode="openai", runtime=SessionRuntime(registry_factory=_SyntheticRegistry,
                                                    backend_factory=mock_backend))
    for structured, user in ((False, "old"), (True, "new"), (False, "again")):
        if c.preferences.structured_reply != structured:
            select_reply_format(w, structured)
        assert not c.api_enabled
        w.api_consent.setChecked(True)
        w.api_button.click()
        assert c.api_enabled
        send(w, user)
        wait(qapp, c.idle_boundary)
    assert [r.structured_reply for r, _ in seen] == [False, True, False]
    assert seen[1][0].history == (("old", "「既存形式。」"),)
    assert seen[2][0].history[-1] == ("new", "「構造化の返答。」")
    assert [("text" in wire_payload(b)) for _, b in seen] == [False, True, False]
    assert c.session_requests_used == 3 and all(b.streams[0].closed for _, b in seen)
