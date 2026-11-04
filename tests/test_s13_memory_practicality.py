"""S13 practical memory scenarios through normal Qt and synthetic HTTP only."""
from dataclasses import replace
from threading import Event
import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox
import pytest

from app.llm.http_offline import SyntheticBackend
from app.normal.catalog import Catalog
from app.normal.storage import NormalStore, NormalTarget
from app.s1.model import InitialWrite, TerminalWrite, digest, identifier, now_us
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


def explicit_mains(store):
    # Scenario setup adopts S16's explicit creation contract; product startup
    # must remain empty until the user performs the corresponding GUI action.
    for cid, _, _ in store.characters:
        assert store.create_main(cid).outcome == "committed"
    store.select_character("s1-akari")


def main_id(store, cid="s1-akari"):
    return next(c.id for c in store.snapshot().conversations
                if c.character_id == cid and c.role == "MAIN")


def seed_turn(store, text, answer, *, cid="s1-akari"):
    conversation = next(c for c in store.snapshot().conversations if c.character_id == cid)
    initial = InitialWrite(store.target.store_id, conversation.id, cid, identifier(),
        conversation.next_seq, text, now_us(), digest("synthetic-persona"), digest("synthetic-context"))
    assert store.write(initial).outcome == "committed"
    terminal = TerminalWrite(initial, identifier(), "SUCCEEDED", answer, None,
        max(now_us(), initial.accepted_at))
    assert store.write(terminal).outcome == "committed"
    return initial.turn_id


@pytest.fixture
def scenario(qapp, gui, tmp_path):
    def create(past=(), *, hook=None, answer="「これは意味評価をしない合成返答です。」"):
        target = NormalTarget.prepare(tmp_path / "synthetic-memory", create=True)
        catalog = Catalog(target.root / "characters")
        store = NormalStore(target, characters=catalog.characters)
        store.open()
        explicit_mains(store)
        ids = []
        try:
            for text, past_answer, cid in past:
                ids.append(seed_turn(store, text, past_answer, cid=cid))
            # Push target history beyond the normal eight-pair recent window.
            for n in range(10):
                seed_turn(store, f"合成の計算課題 {n}", f"「合成の回答 {n}。」")
        finally:
            assert store.close()
        observed = []
        def backend(request, control):
            value = SyntheticBackend(answer)
            observed.append((request, value))
            return value
        c, w = gui(mode="http-offline", target=NormalTarget.prepare(target.root),
                   backend_factory=backend, hook=hook)
        w.show()
        wait(qapp, c.idle_boundary)
        akari = next(x.id for x in c.snapshot.conversations if x.character_id == "s1-akari")
        if c.snapshot.selected != akari:
            w.conversation_box.setCurrentIndex(w.conversation_box.findData(akari))
            wait(qapp, c.idle_boundary)
        return c, w, observed, ids
    return create


def memory_dialog(qapp, w):
    w.memory_button.click()
    d = w._memory_dialog
    assert d is not None
    wait(qapp, lambda: not w.controller.memory_busy and d._pending_operation is None)
    return d


def search(qapp, c, d, query):
    d.tabs.setCurrentIndex(1)
    d.search_edit.setText(query)
    d.search_button.click()
    wait(qapp, lambda: not c.memory_busy and d._pending_operation is None)


def send(qapp, c, w, observed, text):
    before = len(observed)
    w.editor.setPlainText(text)
    w.send_button.click()
    wait(qapp, lambda: c.idle_boundary() and len(observed) == before + 1, timeout=8)
    request, backend = observed[-1]
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert backend.streams and all(s.closed for s in backend.streams)
    raw = b"".join(backend.streams[0].writes)
    payload = json.loads(raw.split(b"\r\n\r\n", 1)[1])
    assert payload["input"][-1]["content"] == text
    assert not c.api_enabled and not c.audio.enabled
    return request, payload


@pytest.mark.parametrize("query", ["白桃", "白桃の約束を教えて"])
def test_selected_long_history_sends_the_same_excerpt_seen_in_gui(qapp, scenario, query):
    fact = "白桃の約束は6月3日。"
    long = "架空の前置きを続けます。" * 500 + fact
    c, w, observed, ids = scenario([("架空の出来事を記録して。", long, "s1-akari")])
    d = memory_dialog(qapp, w)
    search(qapp, c, d, query)
    row = next(i for i in range(d.results_list.count())
               if d.results_list.item(i).data(Qt.UserRole) == ids[0])
    d.results_list.setCurrentRow(row)
    assert fact in d.reference_preview.toPlainText()
    d.results_list.item(row).setCheckState(Qt.Checked)
    d.apply_references_button.click()
    assert c.memory_selected_ids == (ids[0],)
    d.close_button.click()
    request, payload = send(qapp, c, w, observed, "あの日の約束は何だったかな？")
    assert fact not in str(request.history)
    assert fact in request.memory_context
    data = json.loads(payload["input"][0]["content"])
    assert fact in data["items"][0]["assistant"]


def save_note(qapp, c, d, title, body, enabled=True):
    d.tabs.setCurrentIndex(0)
    d.new_note_button.click()
    d.note_title.setText(title)
    d.note_body.setPlainText(body)
    d.note_enabled.setChecked(enabled)
    d.save_note_button.click()
    wait(qapp, lambda: not c.memory_busy and d._pending_operation is None)
    assert not d.dirty
    return d._editing_note


def choose(qapp, c, w, cid):
    index = w.character_box.findData(cid)
    assert index >= 0
    w.character_box.setCurrentIndex(index)
    wait(qapp, c.idle_boundary)
    assert w._selected_character_id() == cid


def test_gui_note_controls_scope_edit_and_restart(qapp, scenario, gui):
    c, w, observed, _ = scenario()
    d = memory_dialog(qapp, w)
    saved = save_note(qapp, c, d, "合成の好み", "架空の飲み物は青葉茶。ACTIVE_A")
    save_note(qapp, c, d, "無効の古い情報", "架空の飲み物は赤砂茶。DISABLED_A", False)
    d.close_button.click()
    r, payload = send(qapp, c, w, observed, "休憩の飲み物は何にしよう？")
    assert "ACTIVE_A" in r.memory_context and "DISABLED_A" not in r.memory_context
    assert "ACTIVE_A" not in payload["instructions"]
    choose(qapp, c, w, "s1-hikari")
    d = memory_dialog(qapp, w)
    assert d.notes_list.count() == 0
    save_note(qapp, c, d, "別の好み", "架空の飲み物は銀葉茶。PRIVATE_B")
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "休憩の飲み物は何にしよう？")
    assert "PRIVATE_B" in r.memory_context and "ACTIVE_A" not in r.memory_context
    choose(qapp, c, w, "s1-akari")
    d = memory_dialog(qapp, w)
    index = next(i for i in range(d.notes_list.count())
                 if d._notes[i].id == saved.id)
    d.notes_list.setCurrentRow(index)
    d.note_body.setPlainText("好みを変更。架空の飲み物は白花茶。UPDATED_A")
    d.save_note_button.click()
    wait(qapp, lambda: not c.memory_busy and d._pending_operation is None)
    assert d._editing_note.revision == 2 and not d.dirty
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "今日の好みで飲み物を選んで。")
    assert "UPDATED_A" in r.memory_context
    assert all(x not in r.memory_context for x in ("ACTIVE_A", "DISABLED_A", "PRIVATE_B"))
    d = memory_dialog(qapp, w)
    d.memory_enabled.click()
    assert not c.memory_enabled and not c.memory_auto_search
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "メモを使わずに短く話そう。")
    assert not r.memory_context
    target = c.storage.target
    w.close()
    wait(qapp, lambda: c.state == "closed")
    reboot, w2 = gui(mode="http-offline", target=NormalTarget.prepare(target.root))
    d = memory_dialog(qapp, w2)
    assert len(d._notes) == 2 and d.memory_enabled.isChecked()
    assert not d.memory_auto_search.isChecked() and not reboot.api_enabled
    assert {n.body for n in d._notes} == {
        "好みを変更。架空の飲み物は白花茶。UPDATED_A", "架空の飲み物は赤砂茶。DISABLED_A"}
    assert next(n for n in d._notes if n.id == saved.id).revision == 2
    d.close_button.click()


def test_search_check_without_apply_is_not_sent_and_apply_is_one_shot(qapp, scenario):
    fact = "架空の合言葉は琥珀流星。"
    c, w, observed, ids = scenario([("星見会の記録。", fact, "s1-akari")])
    d = memory_dialog(qapp, w)
    search(qapp, c, d, "琥珀流星")
    d.results_list.item(0).setCheckState(Qt.Checked)
    assert not c.memory_selected_ids
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "前の合言葉は何だったかな？")
    assert fact not in str(r.history) and not r.memory_context
    d = memory_dialog(qapp, w)
    search(qapp, c, d, "琥珀流星")
    d.results_list.item(0).setCheckState(Qt.Checked)
    d.apply_references_button.click()
    assert c.memory_selected_ids == (ids[0],) and c._memory_selected_query == "琥珀流星"
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "前の合言葉を教えて。")
    assert fact in r.memory_context
    assert not c.memory_selected_ids and not c._memory_selected_query
    r, _ = send(qapp, c, w, observed, "次は別の話をしよう。")
    assert not r.memory_context


def test_preflight_stop_preserves_selected_excerpt_for_next_attempt(qapp, scenario, gui):
    entered, release = Event(), Event()
    hold = [False]
    def hook(stage, command, connection):
        if hold[0] and stage == "memory_before_read":
            entered.set()
            assert release.wait(5)
    c, w, observed, ids = scenario([("架空の約束。", "長い前置き。" * 600 + "白桃の日は6月3日。", "s1-akari")], hook=hook)
    gui.releases.append(release)
    d = memory_dialog(qapp, w)
    search(qapp, c, d, "白桃")
    d.results_list.item(0).setCheckState(Qt.Checked)
    d.apply_references_button.click()
    d.close_button.click()
    hold[0] = True
    w.editor.setPlainText("約束を聞く前に中断する。")
    w.send_button.click()
    wait(qapp, entered.is_set)
    assert c.active is None and c.memory_preparing
    w.stop_button.click()
    hold[0] = False
    release.set()
    wait(qapp, c.idle_boundary)
    assert not observed and w.editor.toPlainText() == "約束を聞く前に中断する。"
    assert c.memory_selected_ids == (ids[0],) and c._memory_selected_query == "白桃"
    r, _ = send(qapp, c, w, observed, "白桃の約束はいつだっけ？")
    assert "白桃の日は6月3日。" in r.memory_context
    assert not c._memory_selected_query


def test_auto_search_is_opt_in_and_no_result_does_not_invent_memory(qapp, scenario):
    fact = "架空の星見会は月灯台で開催。"
    c, w, observed, ids = scenario([("星見会の集合場所を決めよう。", fact, "s1-akari"),
        ("星見会の別キャラだけの秘密。", "別キャラの合言葉 PRIVATE_B_HISTORY", "s1-hikari")])
    r, _ = send(qapp, c, w, observed, "星見会の集合場所を教えて。")
    assert not r.memory_context
    d = memory_dialog(qapp, w)
    d.memory_auto_search.click()
    assert c.memory_auto_search and not c.memory_selected_ids
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "星見会の集合場所をもう一度教えて。")
    assert fact in r.memory_context and "PRIVATE_B_HISTORY" not in r.memory_context
    assert not c.storage.submit("list_memory", "s1-akari").result(3).notes
    d = memory_dialog(qapp, w)
    d.memory_auto_search.click()
    search(qapp, c, d, "ZXQNEVERMATCH938271")
    assert not d._results and not c.memory_selected_ids
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "ZXQNEVERMATCH938271")
    assert not r.memory_context


def test_notes_off_does_not_erase_successful_conversation_history(qapp, scenario):
    fact = "架空の記念日は11月8日。"
    c, w, observed, _ = scenario(answer="「架空の記念日は11月8日ですね。」")
    d = memory_dialog(qapp, w)
    save_note(qapp, c, d, "本人管理の記念日", fact)
    d.close_button.click()
    send(qapp, c, w, observed, "私たちの記念日は？")
    d = memory_dialog(qapp, w)
    d.memory_enabled.click()
    d.close_button.click()
    r, _ = send(qapp, c, w, observed, "続きを話そう。")
    assert not r.memory_context
    assert "11月8日" in str(r.history)


@pytest.mark.parametrize("prefix,ending,query,expected", [
    ("ß" * 2000, "白桃の約束は6月3日。", "白桃", "白桃の約束は6月3日。"),
    ("合成の前置き。" * 700, "Cafe\u0301の約束は6月3日。", "Café", "Caféの約束は6月3日。"),
    ("合成の前置き。" * 700, "カ\u3099ラスの約束は6月3日。", "ガラス", "ガラスの約束は6月3日。"),
])
def test_unicode_search_offsets_preserve_fact_and_original_saved_text(tmp_path, prefix, ending, query, expected):
    store = NormalStore(NormalTarget.prepare(tmp_path / "synthetic-unicode", create=True))
    store.open()
    explicit_mains(store)
    try:
        original = prefix + ending
        tid = seed_turn(store, "架空の約束を記録して。", original)
        found = store.search_memory_history("s1-akari", query)
        assert found.available and len(found.references) == 1
        reference = found.references[0]
        assert expected in reference.assistant
        context = store.memory_context("s1-akari", selected_turn_ids=(tid,), selected_query=query,
                                       conversation_id=main_id(store))
        assert context.search_available and context.references == found.references
        assert len(reference.assistant.encode("utf-8")) <= 2048
        assert store.snapshot().turns[-1].assistant == original
    finally:
        assert store.close()


@pytest.mark.parametrize("query", ["x" * 257, "\u0000", "\ud800", None])
def test_invalid_selection_query_cannot_replace_or_leak_reference(tmp_path, query):
    store = NormalStore(NormalTarget.prepare(tmp_path / "synthetic-invalid", create=True))
    store.open()
    explicit_mains(store)
    try:
        tid = seed_turn(store, "合成の参照", "白桃は6月3日。")
        assert store.save_memory("s1-akari", None, None, "", "利用可能な本人メモ", True, main_id(store)).outcome == "committed"
        context = store.memory_context("s1-akari", selected_turn_ids=(tid,), selected_query=query,
                                       conversation_id=main_id(store))
        assert not context.search_available and not context.references
        assert context.snapshot.available and context.snapshot.notes[0].body == "利用可能な本人メモ"
    finally:
        assert store.close()


def test_selection_query_is_cleared_by_explicit_clear_new_search_and_switch(qapp, scenario):
    c, w, observed, ids = scenario([("架空の星見会。", "白桃の約束は6月3日。", "s1-akari")])
    d = memory_dialog(qapp, w)
    search(qapp, c, d, "白桃")
    d.results_list.item(0).setCheckState(Qt.Checked)
    d.apply_references_button.click()
    assert c._memory_selected_query == "白桃"
    d.clear_references_button.click()
    assert not c.memory_selected_ids and not c._memory_selected_query
    d.apply_references_button.click()
    assert c._memory_selected_query == "白桃"
    search(qapp, c, d, "ZXQNEVERMATCH938271")
    assert not c.memory_selected_ids and not c._memory_selected_query
    search(qapp, c, d, "白桃")
    d.results_list.item(0).setCheckState(Qt.Checked)
    d.apply_references_button.click()
    d.close_button.click()
    choose(qapp, c, w, "s1-hikari")
    assert not c.memory_selected_ids and not c._memory_selected_query and not c._memory_search_query
    r, _ = send(qapp, c, w, observed, "白桃の約束はいつ？")
    assert not r.memory_context and "6月3日" not in str(r.history)
