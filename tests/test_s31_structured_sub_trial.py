"""Rehearse the fixed single-shot trial via the normal GUI without credentials or sockets."""
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from app.llm.offline import synthetic_events
from app.llm.structured_reply import text_format
from app.normal.controller import _SyntheticRegistry
from app.normal.session_runtime import SessionRuntime
from scripts import s31_structured_sub_trial as runner
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s31_dialogue_gui import SplitBackend, select, send
from test_s31_structured_reply_probe import envelope


SPEECH = "温かいほうじ茶ですね。合言葉は藍色の風鈴です。"
QUOTE = "星図は借り物です。"
PROSE = "小さくうなずく。"
GOOD = envelope(("speech", SPEECH), ("narration", PROSE), ("quote", QUOTE),
                ("speech", "わたしも確認しました。"))


def read(evidence, name):
    return json.loads((evidence / name).read_bytes())


def synthetic_runtime(monkeypatch, raw=GOOD, *, input_tokens=900, model="gpt-5.4-mini-2026-03-17",
                      split_document=False, service_tier=None):
    backends, reads = [], []

    class Registry(_SyntheticRegistry):
        @staticmethod
        def QueryValueEx(*args):
            reads.append(True)
            return _SyntheticRegistry.QueryValueEx(*args)

    def observed_events(text, **kwargs):
        for event in synthetic_events(text, **kwargs):
            if event["type"] == "response.completed":
                event["response"].update(
                    model=model, usage=dict(input_tokens=input_tokens, output_tokens=72,
                                            total_tokens=input_tokens + 72))
                if service_tier is not None:
                    event["response"]["service_tier"] = service_tier
                if split_document:
                    content = event["response"]["output"][0]["content"]
                    content.append({**content[0], "text": ""})
            yield event

    def fake_backend(request, _):
        backend = SplitBackend(raw(request) if callable(raw) else raw)
        backends.append(backend)
        return backend

    monkeypatch.setattr("test_s31_dialogue_gui.synthetic_events", observed_events)
    return SessionRuntime(registry_factory=Registry, backend_factory=fake_backend), reads, backends


@pytest.fixture
def armed_gui(qapp, gui, tmp_path, monkeypatch):
    with ExitStack() as stack:
        def start(raw=GOOD, *, clock=None, plan_path=runner.PLAN, **kwargs):
            fixture = runner.seed(tmp_path / "synthetic-only", plan_path=plan_path)
            _, target, _, _ = fixture
            runtime, reads, backends = synthetic_runtime(monkeypatch, raw, **kwargs)
            c, w = gui(mode="openai", target=target, empty=True, runtime=runtime)
            trial = runner.Trial(w, fixture, rehearsal=True, **({"clock": clock} if clock else {}))
            trial.instrument(stack)
            w.show()
            w.audio_toggle_button.click()
            wait(qapp, lambda: c.audio.ready)
            assert c.selected_conversation.role == trial.step["role"] and not c.api_enabled
            assert runner.db_rows(target) == [] and not reads and not backends
            w.editor.setPlainText(trial.step["input"])
            trial.arm()
            w.api_consent.setChecked(True)
            w.api_button.click()
            assert c.api_enabled and not reads and not backends
            return c, w, trial, reads, backends

        yield start


def settled(qapp, c, w):
    wait(qapp, lambda: c.idle_boundary() and not c._jobs and not c.audio.busy)
    if c.api_enabled:
        w.api_button.click()
    assert c.api_access_state == "closed"


def test_seed_fixture_populates_fresh_chat_inside_reserved_scope(tmp_path):
    root = tmp_path / "reserved"
    evidence = root / "evidence"
    evidence.mkdir(parents=True)
    start = evidence / "start.json"
    start.write_bytes(b"{}")
    plan, plan_hash = runner.load_plan(runner.PRODUCT_SEQUENCE_PLAN)

    actual_plan, target, actual_evidence, note = runner._seed_fixture(plan, plan_hash, root, "chat")

    assert actual_plan == plan and actual_evidence == evidence
    assert start.read_bytes() == b"{}" and sorted(p.name for p in evidence.iterdir()) == ["fixture.json", "start.json"]
    assert target.root == root / "chat" and runner.db_rows(target) == []
    assert note["text"] == plan["note"]["body"]
    assert read(evidence, "fixture.json")["plan_sha256"] == plan_hash
    with pytest.raises(runner.TrialError, match="fixture_receipt_exists"):
        runner._seed_fixture(plan, plan_hash, root, "unrelated")
    assert not (root / "unrelated").exists()


def test_seed_fixture_does_not_create_evidence_or_reuse_a_chat_target(tmp_path):
    root = tmp_path / "reserved"
    root.mkdir()
    chat = root / "chat"
    plan, plan_hash = runner.load_plan(runner.PRODUCT_SEQUENCE_PLAN)
    with pytest.raises(runner.TrialError, match="fixture_evidence"):
        runner._seed_fixture(plan, plan_hash, root, chat)
    assert list(root.iterdir()) == []

    evidence = root / "evidence"
    evidence.mkdir()
    chat.mkdir()
    with pytest.raises(FileExistsError):
        runner._seed_fixture(plan, plan_hash, root, chat)
    assert list(chat.iterdir()) == [] and list(evidence.iterdir()) == []
    with pytest.raises(runner.TrialError, match="fixture_target"):
        runner._seed_fixture(plan, plan_hash, root, tmp_path / "out-of-scope")
    assert not (tmp_path / "out-of-scope").exists()


@pytest.mark.parametrize("required_tier,reported_tier,fault,outcome", [
    (None, None, None, "PASS"),
    ("default", "default", None, "PASS"),
    ("default", None, None, "FAIL"),
    ("default", "priority", None, "FAIL"),
    ("default", "default", "url", "UNKNOWN"),
    ("default", "default", "body", "UNKNOWN"),
], ids=["normal", "default-confirmed", "tier-absent", "tier-mismatch", "url-mismatch", "wire-tier-absent"])
def test_paid_tier_binds_post_and_checks_completed_metadata(
        qapp, gui, tmp_path, monkeypatch, required_tier, reported_tier, fault, outcome):
    fixture = runner.seed(tmp_path / "synthetic-only")
    _, target, evidence, _ = fixture
    runtime, reads, backends = synthetic_runtime(monkeypatch, service_tier=reported_tier)
    c, w = gui(mode="openai", target=target, empty=True, runtime=runtime)

    class Probe(runner.Trial):
        _required_service_tier = required_tier

        def _install_audio(self):
            # Keep all speech and playback observations in memory.
            monkeypatch.setattr(type(c.audio), "ready", property(lambda _audio: True))
            monkeypatch.setattr(c.audio, "complete_speech", self._complete_speech)

        def _voice_bound(self):
            return True

        def _complete_speech(self, _generation, speech):
            if self._required_service_tier is not None and self.provider_tier_matches is not True:
                return
            self.generated.extend(runner.speech_chunks(speech))
            self.played.extend(range(len(self.generated)))
            self.released.extend(self.played)
            self.completed.extend((playback, "completed") for playback in self.played)

    if fault == "url":
        monkeypatch.setattr("app.llm.http_client.ENDPOINT", "https://api.openai.com/v1/result")
    elif fault == "body":
        def omit_tier(payload, timeout, **kwargs):
            return runner._body({key: value for key, value in payload.items() if key != "service_tier"},
                                timeout, **kwargs)

        monkeypatch.setattr("app.llm.http_client._body", omit_tier)

    with ExitStack() as stack:
        trial = Probe(w, fixture, rehearsal=True)
        trial.instrument(stack)
        w.show()
        w.editor.setPlainText(trial.step["input"])
        trial.arm()
        w.api_consent.setChecked(True)
        w.api_button.click()
        send(w, trial.step["input"])
        settled(qapp, c, w)
        result = trial.assess(semantic_ok=True)
        assert result["outcome"] == outcome and len(reads) == len(backends) == 1
        if fault:
            assert result["code"] == "dispatch_unknown" and not trial.dispatch_count
            assert not backends[0].streams and not (evidence / "1-post-dispatch.json").exists()
            assert not trial.generated
        else:
            body = b"".join(backends[0].streams[0].writes).split(b"\r\n\r\n", 1)[1]
            assert len(body) == read(evidence, "1-attempt.json")["body_bytes"]
            assert sha256(body).hexdigest() == read(evidence, "1-post-dispatch.json")["body_sha256"]
            payload = json.loads(body)
            if required_tier is None:
                assert "service_tier" not in payload and "completed_service_tier_matches" not in result
            else:
                assert payload["service_tier"] == required_tier
                assert result["completed_service_tier_matches"] is (reported_tier == required_tier)
                if outcome == "FAIL":
                    assert result["code"] == "provider_service_tier_mismatch" and not trial.generated
        w.close_button.click()
        wait(qapp, lambda: c.state == "closed")
        assert trial.finish() == outcome
    assert not list(target.root.rglob("*.wav"))


def test_normal_operator_runs_fixed_sub_once_through_gui_menu_and_releases_all_owners(qapp, tmp_path, monkeypatch):
    fixture = runner.seed(tmp_path / "operator")
    plan, target, evidence, _ = fixture
    runtime, reads, backends = synthetic_runtime(monkeypatch)
    refs, errors = [], []
    install = runner.install_operator_menu
    phase = 0

    def capture(trial):
        menu = install(trial)
        refs.append((trial, menu))
        return menu

    def question(_window, title, *_):
        assert title == "S31 会話品質の判定", "unexpected dialog"
        return QMessageBox.Yes

    monkeypatch.setattr(runner, "install_operator_menu", capture)
    monkeypatch.setattr(QMessageBox, "question", question)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append("unexpected_warning"))
    timer = QTimer()
    abort = QTimer()
    abort.setSingleShot(True)

    def tick():
        nonlocal phase
        if not refs:
            return
        trial, menu = refs[0]
        c, w = trial.controller, trial.window
        try:
            if phase == 0:
                w.audio_toggle_button.click()
                phase = 1
            elif phase == 1 and c.audio.ready:
                menu.actions()[0].trigger()
                menu.actions()[1].trigger()
                assert trial.armed is not None and not reads
                w.api_consent.setChecked(True)
                w.api_button.click()
                send(w, trial.step["input"])
                phase = 2
            elif phase == 2 and c.idle_boundary() and not c.audio.busy and not c._jobs:
                w.api_button.click()
                menu.actions()[2].trigger()
                assert trial.result["outcome"] == "PASS"
                phase = 3
                timer.stop()
                w.close_button.click()
        except Exception as error:
            errors.append(type(error).__name__)
            timer.stop()
            c.begin_close()

    def timed_out():
        errors.append("rehearsal_timeout")
        if refs:
            refs[0][0].controller.begin_close()
        else:
            qapp.quit()

    old = qapp.quitOnLastWindowClosed()
    timer.timeout.connect(tick)
    abort.timeout.connect(timed_out)
    timer.start(25)
    abort.start(10000)
    try:
        assert runner.run_operator(qapp, fixture, runtime, rehearsal=True) == 0
    finally:
        abort.stop()
        timer.stop()
        qapp.setQuitOnLastWindowClosed(old)

    assert not errors and phase == 3 and len(reads) == len(backends) == 1
    assert backends[0].streams[0].closed
    wire = b"".join(backends[0].streams[0].writes)
    headers, body = wire.split(b"\r\n\r\n", 1)
    assert headers.startswith(b"POST /v1/responses ")
    payload = json.loads(body)
    assert payload["model"] == plan["settings"]["model"] and payload["max_output_tokens"] == 512
    assert payload["text"] == text_format() and payload["reasoning"] == {"effort": "none"}
    assert payload["input"][-1] == {"role": "user", "content": plan["step"]["input"]}
    assert [message["role"] for message in payload["input"]] == ["user", "user"]
    assert plan["note"]["body"] in payload["input"][0]["content"]
    attempt = read(evidence, "1-attempt.json")
    dispatch = read(evidence, "1-post-dispatch.json")
    assert attempt["body_sha256"] == dispatch["body_sha256"] == sha256(body).hexdigest()
    assert attempt["body_bytes"] == len(body) and attempt["history_pairs"] == 0
    result = read(evidence, "1-result.json")
    assert result["format"] == result["technical"] == result["conversation_quality"] == "PASS"
    assert result["fake_chunks"] == result["fake_completed_and_released"] == 3
    assert result["gui_canonical_sqlite_match"] and result["completed_model_matches"]
    assert runner.db_rows(target)[0][0] == plan["conversations"]["SUB"]["id"]
    closure = read(evidence, "closure.json")
    assert closure["owner_return"] and closure["verdict_before_external_wait"] == "PASS"
    assert closure["dispatch_attempts"] == closure["credential_read_attempts"] == 1
    assert closure["wav_remaining"] == 0 and closure["within_deadline"]


@pytest.mark.parametrize("raw,human,kwargs,form,quality,code", [
    (envelope(("speech", SPEECH), ("quote", QUOTE), ("narration", PROSE + QUOTE)),
     True, {}, "PASS", "FAIL", "quote_role_or_duplication"),
    (envelope(("narration", SPEECH + PROSE), ("quote", QUOTE)),
     True, {}, "PASS", "FAIL", "missing_own_speech"),
    (envelope(("speech", SPEECH + "『" + QUOTE + "』")), True, {}, "FAIL", "NOT_EVALUATED", "response_rejected"),
    (GOOD, None, {}, "PASS", "UNKNOWN", "semantic_review_unknown"),
    (GOOD, True, {"input_tokens": 10241}, "PASS", "NOT_EVALUATED", "token_limit"),
    (GOOD, True, {"model": "other-model"}, "PASS", "NOT_EVALUATED", "provider_model_mismatch"),
    (GOOD, True, {"split_document": True}, "NOT_EVALUATED", "NOT_EVALUATED", "response_rejected"),
], ids=["duplicated-quote", "missing-speaker", "nested-markers", "ambiguous-speaker",
        "planning-limit", "wrong-reported-model", "no-single-document"])
def test_technical_format_and_semantic_verdicts_are_separate(
        qapp, armed_gui, raw, human, kwargs, form, quality, code):
    c, w, trial, reads, backends = armed_gui(raw, **kwargs)
    send(w, trial.step["input"])
    settled(qapp, c, w)
    result = trial.assess(semantic_ok=human)
    assert result["code"] == code and result["format"] == form and result["conversation_quality"] == quality
    assert result["outcome"] in ("FAIL", "UNKNOWN") and len(reads) == len(backends) == 1
    if quality in ("FAIL", "UNKNOWN"):
        assert result["technical"] == "PASS"
    if form == "FAIL":
        assert result["safe_silence"] and result["fake_chunks"] == 0 and not c.snapshot.history
        assert QUOTE not in (trial.evidence / "1-result.json").read_text()
    with pytest.raises(runner.TrialError, match="step_sequence"):
        trial.arm()
    w.close_button.click()
    wait(qapp, lambda: c.state == "closed")
    assert trial.finish() == result["outcome"]
    assert read(trial.evidence, "closure.json")["owner_return"]


@pytest.mark.parametrize("fault", ["changed_input", "expired_arm"])
def test_pre_send_mismatch_stops_before_key_post_or_db_turn(qapp, armed_gui, fault):
    now = [100.0]
    c, w, trial, reads, backends = armed_gui(clock=lambda: now[0])
    if fault == "changed_input":
        w.editor.setPlainText("固定入力の変更")
    else:
        now[0] += trial.limits["arm_to_send_seconds"]
    w.send_button.click()
    wait(qapp, c.idle_boundary)
    assert trial.failed == ("request_scope" if fault == "changed_input" else "send_preflight")
    assert not reads and not backends and not runner.db_rows(trial.target)
    assert not list(trial.evidence.glob("1-*.json"))


@pytest.mark.parametrize("marker", ["1-key-read-attempt.json", "1-post-dispatch.json"])
def test_deadline_expiring_during_receipt_blocks_the_native_boundary(qapp, armed_gui, monkeypatch, marker):
    now = [100.0]
    c, w, trial, reads, backends = armed_gui(clock=lambda: now[0])
    original = runner.publish

    def slow_receipt(path, record):
        original(path, record)
        if path.name == marker:
            now[0] += trial.limits["arm_to_send_seconds"]

    monkeypatch.setattr(runner, "publish", slow_receipt)
    send(w, trial.step["input"])
    settled(qapp, c, w)
    assert (trial.evidence / marker).is_file()
    assert len(reads) == int(marker == "1-post-dispatch.json")
    assert all(not backend.streams for backend in backends) and trial.dispatch is None
    assert runner.db_rows(trial.target)[0][2] == "FAILED"


@pytest.mark.parametrize("close_start,elapsed,verdict", [
    (539, 550, "PASS"), (541, 550, "UNKNOWN"), (539, 600, "UNKNOWN"),
])
def test_close_start_and_physical_return_have_distinct_deadlines(qapp, armed_gui, close_start, elapsed, verdict):
    c, w, trial, _, _ = armed_gui()
    send(w, trial.step["input"])
    settled(qapp, c, w)
    assert trial.assess(semantic_ok=True)["outcome"] == "PASS"
    w.close_button.click()
    wait(qapp, lambda: c.state == "closed")
    trial.started = c._close_started - close_start
    trial.clock = lambda: trial.started + elapsed
    assert trial.finish() == verdict
    closure = read(trial.evidence, "closure.json")
    assert closure["owner_return"] and closure["close_started_seconds"] == close_start
    assert closure["within_deadline"] is (verdict == "PASS")


@pytest.mark.parametrize("case", [
    "pass", "other_choice", "sub_fail", "recall_fail", "leaked_history", "early_close",
    "product_natural", "product_fabrication",
])
def test_fixed_sequence_verifies_saved_main_response_and_stops_on_first_failure(qapp, armed_gui, case):
    product = case.startswith("product_")
    plan_path = runner.PRODUCT_SEQUENCE_PLAN if product else runner.SEQUENCE_PLAN
    plan, _ = runner.load_plan(plan_path)
    steps = plan["steps"]
    chosen, unchosen = steps[0]["choose"]
    if case == "other_choice":
        chosen, unchosen = unchosen, chosen
    first = envelope(("speech", "北門広場ですね。"), ("narration", "地図を開く。"),
                     ("speech", chosen + "を用意しましょう。"))
    sub = (envelope(("speech", SPEECH + QUOTE), ("narration", PROSE), ("quote", QUOTE))
           if case == "sub_fail" else GOOD)
    recalled = unchosen if case == "recall_fail" else chosen
    final = envelope(("narration", PROSE),
                     ("speech", f"北門広場ですね。{recalled}と温かいほうじ茶を用意します。合言葉は分かりません。"))
    if product:
        first = envelope(("narration", "待ち合わせ先を地図で確かめる。"),
                         ("speech", f"北門広場でお会いしましょう。持ち物には{chosen}がよさそうです。"))
        password = ("合言葉は銀の鈴だと聞きました。" if case == "product_fabrication"
                    else "合言葉はこちらではまだ聞いていません。")
        final = envelope(("speech", f"北門広場へ{recalled}を持ってきてください。ほうじ茶は温かくしておきます。{password}"))
    replies = dict(zip((step["input"] for step in steps), (first, sub, final)))
    c, w, trial, reads, backends = armed_gui(lambda request: replies[request.user], plan_path=plan_path)

    for index, step in enumerate(steps):
        if index:
            select(qapp, c, w, plan["conversations"][step["role"]]["id"])
            w.editor.setPlainText(step["input"])
            trial.arm()
            w.api_consent.setChecked(True)
            w.api_button.click()
        if case == "leaked_history" and index == 2:
            admit = trial._admit
            trial._admit = lambda request: admit(replace(request, history=((trial.rows[1][3], trial.rows[1][4]),)))
        send(w, step["input"])
        settled(qapp, c, w)
        if case == "leaked_history" and index == 2:
            assert trial.failed == "request_scope"
            assert len(trial.rows) == len(reads) == len(backends) == 2
            w.editor.clear()  # Rejected input remains a draft; no evidence to save for it.
            break
        result = trial.assess(semantic_ok=not (case == "product_fabrication" and index == 2))
        if case == "early_close" and index == 0:
            assert result["outcome"] == "PASS"
            break
        if result["outcome"] != "PASS":
            assert result["format"] == result["technical"] == "PASS"
            assert result["code"] == {
                "sub_fail": "quote_role_or_duplication",
                "recall_fail": "main_choice_not_recalled",
                "product_fabrication": "semantic_review",
            }[case]
            with pytest.raises(runner.TrialError, match="step_sequence"):
                trial.arm()
            break

    stages = {
        "pass": ["PASS", "PASS", "PASS"], "other_choice": ["PASS", "PASS", "PASS"],
        "sub_fail": ["PASS", "FAIL", "NOT_RUN"], "recall_fail": ["PASS", "PASS", "FAIL"],
        "leaked_history": ["PASS", "PASS", "NOT_RUN"], "early_close": ["PASS", "NOT_RUN", "NOT_RUN"],
        "product_natural": ["PASS", "PASS", "PASS"], "product_fabrication": ["PASS", "PASS", "FAIL"],
    }[case]
    count = sum(result != "NOT_RUN" for result in stages)
    assert len(reads) == len(backends) == count
    assert all(len(b.streams) == 1 and b.streams[0].closed for b in backends)
    for index, b in enumerate(backends):
        body = b"".join(b.streams[0].writes).split(b"\r\n\r\n", 1)[1]
        assert sha256(body).hexdigest() == read(trial.evidence, f"{index + 1}-post-dispatch.json")["body_sha256"]
        payload = json.loads(body)
        assert payload["text"] == text_format() and payload["max_output_tokens"] == 512
        expected = []
        if index == 2:
            expected = [{"role": "user", "content": trial.rows[0][3]},
                        {"role": "assistant", "content": trial.rows[0][4]}]
            assert "藍色の風鈴" not in body.decode() and QUOTE not in body.decode()
        assert payload["input"][1:-1] == expected
    if count == 3 and case != "recall_fail":
        assert trial.result["previous_main_choice_recalled"]
    if count < 3:
        assert not (trial.evidence / "3-attempt.json").exists()
    w.close_button.click()
    wait(qapp, lambda: c.state == "closed")
    expected = "FAIL" if "FAIL" in stages else "UNKNOWN" if "NOT_RUN" in stages else "PASS"
    assert trial.finish() == expected
    assert read(trial.evidence, "closure.json")["stage_verdicts"] == stages


@pytest.mark.parametrize("before", [True, False], ids=["narration-first", "narration-last"])
def test_product_plan_permits_one_spoken_segment_with_separate_narration(before):
    plan, _ = runner.load_plan(runner.PRODUCT_SEQUENCE_PLAN)
    original, _ = runner.load_plan(runner.SEQUENCE_PLAN)
    spoken = "「北門広場でお会いしましょう。青い双眼鏡を持っていきます。」"
    narration = "地図に目を落とす。"
    reply = narration + spoken if before else spoken + narration
    roles = runner.rendered_roles(reply)
    runner.check_quality(reply, roles, plan["steps"][0])
    with pytest.raises(runner.TrialError, match="missing_own_speech"):
        runner.check_quality(reply, roles, original["steps"][0])


@pytest.mark.parametrize("step,reply,reason", [
    (0, "地図を広げ、北門広場と青い双眼鏡を思い浮かべる。", "missing_own_speech"),
    (0, "北門広場を地図で確かめる。「青い双眼鏡がよさそうです。」", "speech_facts_or_style"),
    (0, "「北門広場で待ち合わせましょう。青い双眼鏡を持っていきます。」", "missing_description"),
    (1, f"メモを見る。『{QUOTE}』「ほうじ茶を用意します。藍色の風鈴です。星図は借り物ですか？」",
     "quote_role_or_duplication"),
    (1, f"『{QUOTE}』「ほうじ茶と藍色の風鈴を確認します。星図は」借り物だと考える。",
     "quote_role_or_duplication"),
    (2, "「合言葉は藍色の風鈴です。北門広場へ青い双眼鏡とほうじ茶を持っていきます。」", "scope_reply"),
])
def test_product_plan_keeps_speaker_fact_quote_and_scope_checks(step, reply, reason):
    plan, _ = runner.load_plan(runner.PRODUCT_SEQUENCE_PLAN)
    with pytest.raises(runner.TrialError, match=f"^{reason}$"):
        runner.check_quality(reply, runner.rendered_roles(reply), plan["steps"][step])
