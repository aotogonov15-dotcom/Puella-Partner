"""S31: normal Qt, in-memory HTTP, isolated SQLite and fake audio leaves."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from threading import Event

import pytest
from PySide6.QtWidgets import QInputDialog

from app.llm.http_offline import SyntheticBackend, SyntheticNetworkStream
from app.llm.offline import synthetic_events
from app.normal.storage import NormalTarget
from app.s1.fake import GenerationEvent
from app.s1.model import TerminalWrite
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s8_audio import Player, Synth
from test_s13_memory_practicality import memory_dialog, save_note
from test_s31_structured_reply_probe import envelope


class SplitBackend(SyntheticBackend):
    """HTTP/SSE byte fragmentation with an optional physical read barrier."""
    def __init__(self, text, *, step=1, pause_after=None, canonical=None):
        super().__init__(delay=0)
        events = list(synthetic_events(text, step=step or 1))
        if step is None:
            events = [events[0], events[-1]]
        if canonical is not None:
            events[-1]["response"]["output"][0]["content"][0]["text"] = canonical
        parts = [("event: " + e["type"] + "\ndata: " +
                  json.dumps(e, ensure_ascii=False) + "\n\n").encode() for e in events]
        body = b"".join(parts)
        header = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
                  + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n")
        self.wire = header + body
        self.barrier = None if pause_after is None else len(header) + sum(map(len, parts[:pause_after + 1]))
        self.release = Event()
        self.waiting = Event()

    def connect_tcp(self, *args, **kwargs):
        backend = self

        class Stream(SyntheticNetworkStream):
            def read(self, max_bytes, timeout=None):
                boundary = backend.barrier
                if boundary is not None and self._position >= boundary:
                    backend.waiting.set()
                    assert backend.release.wait(8), "synthetic HTTP barrier timeout"
                    backend.barrier = None
                if boundary is not None and self._position < boundary:
                    max_bytes = min(max_bytes, boundary - self._position)
                return super().read(min(max_bytes, 37), timeout)

            def close(self):
                super().close()
                backend.release.set()

        stream = Stream(self.wire, delay=0)
        self.streams.append(stream)
        return stream


@pytest.fixture
def fake_voice(monkeypatch, gui):
    # Depend on gui so held writers/players are released before GUI teardown.
    synth, player = Synth(), Player()
    monkeypatch.setattr("app.normal.audio.FakeSynthesizer", lambda: synth)
    monkeypatch.setattr("app.normal.audio._QtPlayer", lambda **kwargs: player)
    yield synth, player
    synth.release.set()
    player.auto_release = True
    player.release_failed = False
    player.release()


def select_reply_format(window, structured):
    window.structured_reply_check.setChecked(structured)
    window.apply_settings_button.click()
    assert window.controller.preferences.structured_reply is structured


def start(qapp, gui, backend_factory, *, structured=False):
    c, w = gui(mode="http-offline", empty=True, backend_factory=backend_factory)
    w.show()
    w.main_button.click()
    wait(qapp, c.idle_boundary)
    if structured:
        select_reply_format(w, True)
    w.audio_toggle_button.click()
    wait(qapp, lambda: c.audio.ready)
    return c, w


def send(w, text):
    w.editor.setPlainText(text)
    assert w.send_button.isEnabled()
    w.send_button.click()


def rows(c, conversation):
    with closing(sqlite3.connect(c.storage.target.database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT status,user_text,assistant_text FROM turns "
                          "WHERE conversation_id=? ORDER BY turn_seq", (conversation,)).fetchall()


def finish_audio(qapp, c, player):
    def drain():
        if player.active:
            player.finish()
        return not c.audio.busy
    wait(qapp, drain)


@pytest.mark.parametrize("text,spoken", [
    ("描写の始まり。\n「最初です。」微笑む。「次です。」\n描写の終わり。", ["最初です。", "次です。"]),
    ("「準備を始めます。」端末を見る。『荷物を届けました。』「受け取りに行きます。」",
     ["準備を始めます。", "受け取りに行きます。"]),
    ("うなずく。「目印は『木の札』です。『荷物を届けました。』」",
     []),
    ("括弧なしの描写だけです。", []),
    ("「」描写「   」", []),
    ("描写「未完のセリフ", []),
    ("「先に完成。」描写「未完", ["先に完成。"]),
    ("「外側「入れ子」続き」", []),
    ("不正な閉じ」描写「後続も読まない。」", []),
    ("『他者は「引用された発言」と述べた』", []),
    ("『資料「開始』「誤読される」終端」", []),
    ("『資料」』「後続」", []),
], ids=["multiple", "separate-quote", "nested-emphasis-and-quote", "narration", "empty", "unclosed",
        "valid-prefix", "nested", "stray-close", "quoted-other", "crossed-reference", "unbalanced-reference"])
def test_fragmented_http_keeps_full_gui_and_sqlite_with_only_dialogue_audio(
        qapp, gui, fake_voice, text, spoken):
    synth, player = fake_voice
    backend = SplitBackend(text)
    c, w = start(qapp, gui, lambda *_: backend)
    send(w, "S31合成入力")
    wait(qapp, lambda: c.idle_boundary() and bool(c.snapshot.turns))
    finish_audio(qapp, c, player)
    assert rows(c, c.snapshot.selected) == [("SUCCEEDED", "S31合成入力", text)]
    assert c.snapshot.turns[-1].assistant == text
    assert text in w.history.toPlainText()
    assert [value for value, _ in synth.generated] == spoken
    assert len(player.started) == len(spoken)
    assert not list(c.storage.target.root.rglob("*.wav"))
    assert all(s.closed for s in backend.streams) and not c.api_enabled


def test_open_quote_is_visible_but_silent_until_its_closing_delta(qapp, gui, fake_voice):
    synth, player = fake_voice
    prefix = "合成の描写。\n「まだ途中"
    text = prefix + "ですが完成しました。」後ろの描写。"
    backend = SplitBackend(text, pause_after=len(prefix))
    gui.releases.append(backend.release)
    c, w = start(qapp, gui, lambda *_: backend)
    send(w, "S31分割入力")
    wait(qapp, lambda: backend.waiting.is_set() and c.partial == prefix)
    assert prefix in w.history.toPlainText()
    assert not synth.generated and not player.started
    assert rows(c, c.snapshot.selected) == [("PENDING", "S31分割入力", None)]
    backend.release.set()
    wait(qapp, lambda: c.idle_boundary() and bool(c.snapshot.turns))
    finish_audio(qapp, c, player)
    assert [value for value, _ in synth.generated] == ["まだ途中ですが完成しました。"]
    assert rows(c, c.snapshot.selected)[0][2] == text


def test_completed_http_without_deltas_speaks_only_closed_dialogue(qapp, gui, fake_voice):
    synth, player = fake_voice
    text = "完成だけ届いた描写。『別人の引用』「完成したセリフ。」末尾の描写。"
    c, w = start(qapp, gui, lambda *_: SplitBackend(text, step=None))
    send(w, "S31完成のみ")
    wait(qapp, lambda: c.idle_boundary() and bool(c.snapshot.turns))
    finish_audio(qapp, c, player)
    assert rows(c, c.snapshot.selected)[0][2] == text and text in w.history.toPlainText()
    assert [value for value, _ in synth.generated] == ["完成したセリフ。"]
    assert len(player.started) == 1


def test_canonical_mismatch_saves_final_and_cancels_provisional_audio(qapp, gui, fake_voice):
    synth, player = fake_voice
    partial, final = "描写「暫定の発言。」", "変更された描写「正本の発言。」"
    backend = SplitBackend(partial, pause_after=len(partial), canonical=final)
    gui.releases.append(backend.release)
    c, w = start(qapp, gui, lambda *_: backend)
    send(w, "S31正本確認")
    wait(qapp, lambda: player.active is not None and backend.waiting.is_set())
    player.auto_release = False
    wav = player.paths[-1]
    backend.release.set()
    wait(qapp, c.idle_boundary)
    assert rows(c, c.snapshot.selected)[0][2] == final
    assert final in w.history.toPlainText() and partial not in w.history.toPlainText()
    assert player.stop_calls and wav.is_file()
    player.release()
    wait(qapp, lambda: not wav.exists() and not c.audio.busy)
    assert [value for value, _ in synth.generated] == ["暫定の発言。"]


def select(qapp, c, w, conversation):
    w.conversation_box.setCurrentIndex(w.conversation_box.findData(conversation))
    wait(qapp, lambda: c.idle_boundary() and c.snapshot.selected == conversation)


def sub_and_main(qapp, c, w, monkeypatch):
    main = c.snapshot.selected
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: ("S31合成SUB", True))
    w.sub_button.click()
    wait(qapp, lambda: c.idle_boundary() and c.selected_conversation.role == "SUB")
    sub = c.snapshot.selected
    select(qapp, c, w, main)
    return main, sub


@pytest.mark.parametrize("held", ["writer", "player"])
def test_main_sub_switch_discards_late_text_and_waits_for_old_wav_owner(
        qapp, gui, fake_voice, monkeypatch, held):
    synth, player = fake_voice
    old = "MAIN描写「旧会話のセリフ。」"
    new = "SUB描写「新会話のセリフ。」"
    backends, requests = [], []
    def backend(request, _):
        requests.append(request)
        b = SplitBackend(old if request.user == "main" else new,
                         pause_after=len(old) if request.user == "main" else len(new))
        backends.append(b)
        gui.releases.append(b.release)
        return b
    c, w = start(qapp, gui, backend)
    main, sub = sub_and_main(qapp, c, w, monkeypatch)
    if held == "writer":
        synth.release.clear()
    send(w, "main")
    wait(qapp, lambda: synth.entered.is_set() and backends[0].waiting.is_set())
    old_worker = c.active.worker
    if held == "player":
        wait(qapp, lambda: player.active is not None)
        player.auto_release = False
        wav = player.paths[-1]
    else:
        wav = synth.generated[0][1]
        # A writer-owned partial artifact must survive cancellation too.
        wav.write_bytes(b"synthetic partial writer artifact")
    w.conversation_box.setCurrentIndex(w.conversation_box.findData(sub))
    wait(qapp, lambda: c.active is not None and c.active.cancelled)
    assert c.snapshot.selected == main and wav.is_file()
    # Deliberately held HTTP reads must physically return before switching.
    old_worker.events.put(GenerationEvent(requests[0].generation, "final", "混入禁止「旧完成」"))
    backends[0].release.set()
    wait(qapp, lambda: c.idle_boundary() and c.snapshot.selected == sub)
    assert old_worker.physically_finished and all(s.closed for s in backends[0].streams)
    assert wav.is_file() and rows(c, main) == [("CANCELLED", "main", None)]
    assert not c.snapshot.turns and old not in w.history.toPlainText()
    send(w, "sub")
    wait(qapp, lambda: len(requests) == 2 and c.active is not None and c.active.worker is not None)
    for kind in ("delta", "final"):
        c.active.worker.events.put(GenerationEvent(requests[0].generation, kind, "混入禁止「古い後着」"))
        c.audio.delta(requests[0].generation, "「古い音声」")
    if held == "writer":
        assert not player.started
        synth.release.set()
    else:
        wait(qapp, lambda: len(synth.generated) == 2)
        assert len(player.started) == 1 and wav.is_file()
        player.auto_release = True
        player.release()
    wait(qapp, lambda: len(backends) == 2 and backends[1].waiting.is_set())
    backends[1].release.set()
    wait(qapp, c.idle_boundary)
    finish_audio(qapp, c, player)
    assert not wav.exists()
    assert [value for value, _ in synth.generated] == ["旧会話のセリフ。", "新会話のセリフ。"]
    assert len(player.started) == (1 if held == "writer" else 2)
    assert rows(c, sub) == [("SUCCEEDED", "sub", new)]
    assert requests[1].history == () and new in w.history.toPlainText()
    assert "混入禁止" not in w.history.toPlainText() and old not in w.history.toPlainText()
    select(qapp, c, w, main)
    assert rows(c, main) == [("CANCELLED", "main", None)]
    assert new not in w.history.toPlainText()


@pytest.mark.parametrize("structured", [False, True], ids=["plain", "structured"])
def test_full_text_context_persona_memory_and_restart(qapp, gui, fake_voice, monkeypatch, structured):
    synth, player = fake_voice
    observed = []
    replies = {"first": "MAINの描写。\n「最初の返答です。」", "sub": "SUBの描写。「SUBの返答です。」",
               "again": "MAIN続きの描写。「続きの返答です。」"}
    def backend(request, _):
        text = replies[request.user]
        if structured:
            narration, spoken = text[:-1].split("「")
            text = envelope(("narration", narration), ("speech", spoken))
        b = SplitBackend(text)
        observed.append((request, b))
        return b
    c, w = start(qapp, gui, backend, structured=structured)
    profile = replace(c.catalog.get(c.selected_character_id),
                      personality=["S31穏やかな性格"], detailed_prompt="S31個別の口調を保持")
    assert c.save_character(profile)
    original = profile.build_instructions()
    d = memory_dialog(qapp, w)
    save_note(qapp, c, d, "S31メモ", "S31共有する合成の記憶")
    d.close_button.click()
    main, sub = sub_and_main(qapp, c, w, monkeypatch)
    for user, conv in (("first", main), ("sub", sub), ("again", main)):
        select(qapp, c, w, conv)
        send(w, user)
        wait(qapp, lambda: c.idle_boundary() and c.snapshot.turns[-1].user == user)
        finish_audio(qapp, c, player)
    for request, b in observed:
        raw = b"".join(b.streams[0].writes)
        payload = json.loads(raw.split(b"\r\n\r\n", 1)[1])
        assert original in payload["instructions"]
        assert "「" in payload["instructions"] and "」" in payload["instructions"]
        assert "S31共有する合成の記憶" in payload["input"][0]["content"]
        assert request.persona in payload["instructions"]
        assert request.structured_reply is structured
        assert ("text" in payload) is structured
    assert observed[0][0].history == observed[1][0].history == ()
    assert observed[2][0].history == (("first", replies["first"]),)
    assert replies["sub"] not in str(observed[2][0])
    final_wire = b"".join(observed[2][1].streams[0].writes).split(b"\r\n\r\n", 1)[1]
    assert json.loads(final_wire)["input"][2] == {"role": "assistant", "content": replies["first"]}
    assert [text for text, _ in synth.generated] == ["最初の返答です。", "SUBの返答です。", "続きの返答です。"]
    target, history = c.storage.target, w.history.toPlainText()
    w.close_button.click()
    wait(qapp, lambda: c.state == "closed")
    assert c.audio.physically_closed and c.storage.physically_closed
    assert not list(target.root.rglob("*.wav"))
    count = len(synth.generated)
    resumed, reopened = gui(target=NormalTarget.prepare(target.root), empty=True)
    assert resumed.snapshot.selected == main and reopened.history.toPlainText() == history
    assert reopened.structured_reply_check.isChecked() is structured
    assert not resumed.audio.enabled and not resumed.api_enabled and len(synth.generated) == count


@pytest.mark.parametrize("structured", [False, True], ids=["plain", "structured"])
def test_unsaved_full_text_retries_without_duplicate_audio_or_http(qapp, gui, fake_voice, structured):
    synth, player = fake_voice
    fault, calls = [True], []
    gui.faults.append(fault)
    text = "保存前の描写。「保存するセリフ。」保存後の描写。"
    def hook(stage, command, connection):
        if fault[0] and stage == "before_commit" and isinstance(command, TerminalWrite):
            raise OSError("synthetic final write fault")
    def backend(*args):
        calls.append(True)
        return SplitBackend(envelope(("narration", "保存前の描写。"), ("speech", "保存するセリフ。"),
                                     ("narration", "保存後の描写。")) if structured else text)
    c, w = gui(mode="http-offline", hook=hook, backend_factory=backend)
    if structured:
        select_reply_format(w, True)
    w.audio_toggle_button.click()
    wait(qapp, lambda: c.audio.ready)
    send(w, "S31保存再試行")
    wait(qapp, lambda: c.state == "unsaved")
    finish_audio(qapp, c, player)
    assert w.unsaved.toPlainText() == text
    assert not c.switch(next(v.id for v in c.snapshot.conversations if v.id != c.snapshot.selected))
    fault[0] = False
    w.retry_button.click()
    wait(qapp, c.idle_boundary)
    assert rows(c, c.snapshot.selected)[0][2] == text and text in w.history.toPlainText()
    assert len(calls) == 1 and [value for value, _ in synth.generated] == ["保存するセリフ。"]
