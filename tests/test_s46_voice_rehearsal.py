"""Normal paid GUI via mock HTTP, a modelled registered voice and silent output."""

from contextlib import ExitStack
import os
from pathlib import Path

import pytest

from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.native_peer import offline_native_peer_factory
from app.normal.reference_audio import DIRECTORY
from app.s1.model import digest
from scripts import s31_structured_sub_trial as s31
from scripts.s46_paid_voice_trial import PaidVoiceTrial
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s27_gui import no_physical_player
from test_s31_dialogue_gui import select, send
from test_s31_structured_reply_probe import envelope
from test_s31_structured_sub_trial import PROSE, QUOTE, SPEECH, read, synthetic_runtime
from test_s40_reference_audio import make_wav
from test_s8_audio import Player


CASES = {
    "pass": (3, None),
    "invalid_document": (1, "s46_review_required"),
    "quote_as_speech": (2, "quote_role_or_duplication"),
    "speech_cap": (1, "s46_speech_cap"),
    "speech_byte_cap": (1, "s46_speech_cap"),
    "usage_unknown": (1, "usage_unknown"),
    "unapproved_reply": (1, "s46_review_required"),
    "changed_view": (1, "s46_gui_reply"),
    "changed_saved_id": (1, "s46_canonical_reply"),
    "stale_selection": (1, "s46_settlement"),
    "mismatch_at_peer": (1, "s46_clip_scope"),
    "deadline_during_release": (1, "s46_release_boundary"),
}


@pytest.mark.skipif(os.name != "nt", reason="Windows registered WAV custody")
@pytest.mark.parametrize("case", CASES)
def test_paid_sequence_releases_only_saved_reviewed_speech(qapp, gui, tmp_path, monkeypatch, no_physical_player, case):
    plan, target, evidence, _note = fixture = s31.seed(tmp_path / "s46-isolated", plan_path=s31.PRODUCT_SEQUENCE_PLAN)
    stop_at, stop_reason = CASES[case]
    first_speech = (("speech", "北門広場でお会いしましょう。青い双眼鏡がよさそうです。"),)
    if case == "speech_cap":
        first_speech += (("speech", "星を見ましょう。"), ("speech", "一緒に行きましょう。"))
    if case == "speech_byte_cap":
        first_speech = (("speech", first_speech[0][1].replace("。", "、", 1) + "あ" * 81 + "。"),)
    first = envelope(("narration", "地図を開く。"), *first_speech)
    if case == "invalid_document":
        first = first[:-1]
    sub_speech = SPEECH + QUOTE if case == "quote_as_speech" else SPEECH
    sub = envelope(("speech", sub_speech), ("narration", PROSE), ("quote", QUOTE))
    last = envelope(("speech", "北門広場へ青い双眼鏡をお持ちください。ほうじ茶は温かくし、合言葉はまだ聞いていません。"))
    replies = dict(zip((step["input"] for step in plan["steps"]), (first, sub, last), strict=True))
    runtime, reads, backends = synthetic_runtime(monkeypatch, lambda request: replies[request.user])
    peers, frames = [], []
    trial = None
    player = Player()

    def peer_factory(spec):
        peer = offline_native_peer_factory(spec)
        peers.append(peer)
        request = peer.request

        def enforce(frame, cancellation=None):
            if frame["type"] == "generate":
                text = "異なる発話です。" if case == "mismatch_at_peer" else frame["text"]
                trial.consume_clip(text)
            reply = request(frame, cancellation)
            frames.append((frame, reply))
            return reply

        peer.request = enforce
        return peer

    voice = ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), peer_factory)
    c, w = gui(mode="openai", target=target, empty=True, runtime=runtime, managed_voice=voice)
    source = make_wav(tmp_path / "synthetic.wav")
    assert c.register_reference_audio(c.selected_character_id, source, None)
    wait(qapp, lambda: not c.protection_busy)
    assert c.protection_result.outcome == "complete"
    stored = target.root / DIRECTORY / (c.selected_character_id + ".wav")
    assert stored.read_bytes() == source.read_bytes()
    assert not c.api_enabled and not w.send_button.isEnabled() and not c.audio.enabled

    with ExitStack() as instrumentation:
        trial = PaidVoiceTrial(w, fixture, player_factory=lambda **_: player)
        trial.instrument(instrumentation)
        poll = player.poll

        def trace():
            events = poll()
            for kind, identity, outcome in events:
                if kind == "started":
                    trial.played.append(identity)
                elif kind == "terminal":
                    trial.completed.append((identity, outcome))
                elif kind == "released":
                    trial.released.append(identity)
            return events

        monkeypatch.setattr(player, "poll", trace)
        if case == "usage_unknown":
            monkeypatch.setattr(c.usage_ledger, "finish", lambda *_, **__: None)
        w.show()
        w.audio_toggle_button.click()
        wait(qapp, lambda: c.audio_ready)
        assert len(peers) == 1

        for index, step in enumerate(plan["steps"], 1):
            conv = plan["conversations"][step["role"]]["id"]
            if index != 1:
                select(qapp, c, w, conv)
            w.editor.setPlainText(step["input"])
            trial.arm()
            w.api_consent.setChecked(True)
            w.api_button.click()
            offset = len(trial.generated)
            send(w, step["input"])
            wait(qapp, lambda: c.idle_boundary() and not c._jobs)
            if case == "invalid_document":
                assert trial.document_format == "FAIL" and trial.held is None
            else:
                assert c.api_enabled and trial.held is not None
                w.api_button.click()
            assert c.api_access_state == "closed"
            assert len(trial.generated) == len(player.started) == offset
            assert not list((target.root / "audio").rglob("*.wav"))
            assert not (evidence / f"{index}-speech-release.json").exists()
            if index == stop_at and stop_reason is not None:
                if case == "changed_view":
                    w.history.setPlainText(w.history.toPlainText() + "\n異なる会話")
                if case == "changed_saved_id":
                    db_rows = s31.db_rows

                    def changed_id(target):
                        conv, ident, *rest = db_rows(target)[0]
                        different = ("1" if ident[0] == "0" else "0") + ident[1:]
                        return [(conv, different, *rest)]

                    monkeypatch.setattr(s31, "db_rows", changed_id)
                if case == "deadline_during_release":
                    publish = s31.publish

                    def crosses_deadline(path, record):
                        publish(path, record)
                        if path.name.endswith("-speech-release.json"):
                            clock = trial.clock
                            trial.clock = lambda: clock() + 600

                    monkeypatch.setattr(s31, "publish", crosses_deadline)
                if case == "stale_selection":
                    select(qapp, c, w, plan["conversations"]["SUB"]["id"])
                    select(qapp, c, w, conv)
                if case == "mismatch_at_peer":
                    trial.release_after_review(semantic_ok=True)
                    wait(qapp, lambda: trial.failed == stop_reason and not c.audio.busy)
                else:
                    with pytest.raises(s31.TrialError, match=stop_reason):
                        trial.release_after_review(semantic_ok=case != "unapproved_reply")
                    assert (evidence / f"{index}-speech-release.json").exists() is (case == "deadline_during_release")
                assert len(trial.generated) == len(player.started) == offset
                with pytest.raises(s31.TrialError, match="step_sequence"):
                    trial.arm()
                break
            trial.release_after_review(semantic_ok=True)
            if case == "pass" and index == 1:
                wait(qapp, lambda: player.active is not None)
                player.auto_release = False
                player.finish()
                c.audio.poll()
                assert player.paths[-1].is_file() and len(trial.released) == offset
                with pytest.raises(s31.TrialError, match="step_sequence"):
                    trial.arm()
                player.release()
                player.auto_release = True

            def settle_audio():
                if player.active is not None:
                    player.finish()
                return not c.audio.busy

            wait(qapp, settle_audio)
            result = trial.assess(semantic_ok=True)
            assert result["outcome"] == "PASS"
            sealed = read(evidence, f"{index}-speech-release.json")
            assert sealed["conversation_id"] == conv and sealed["turn_id"] == result["turn_id"]
            assert sealed["reply_sha256"] == result["reply_sha256"]
            assert sealed["chunk_sha256"] == [digest(text) for text in trial.generated[offset:]] == result["speech_sha256"]
            assert len(sealed["chunk_sha256"]) in (1, 2)
            assert set(sealed) == {"execution", "conversation_id", "turn_id", "generation",
                                  "reply_sha256", "chunk_sha256", "chunk_bytes"}

        assert len(reads) == len(backends) == trial.dispatch_count == stop_at
        assert all(len(backend.streams) == 1 and backend.streams[0].closed for backend in backends)
        assert len(s31.db_rows(target)) == stop_at
        before_close = [(frame, reply) for frame, reply in frames if frame["type"] == "prepare_voice"]
        assert len(before_close) == 1
        prepared = before_close[0][1]["prepared_voice_id"]
        assert before_close[0][0]["reference"]["files"] == [str(stored)]
        synthesis = [(frame, reply) for frame, reply in frames if frame["type"] == "generate"]
        assert all(frame["prepared_voice_id"] == prepared and reply["cache_hit"] is True for frame, reply in synthesis)
        assert [frame["text"] for frame, _ in synthesis] == trial.generated
        assert [read(evidence, f"{i}-attempt.json")["history_pairs"] for i in range(1, stop_at + 1)] == [0, 0, 1][:stop_at]
        assert all(not (evidence / f"{i}-attempt.json").exists() for i in range(stop_at + 1, 4))
        w.close_button.click()
        wait(qapp, lambda: c.state == "closed")
        assert c.storage.physically_closed and c.audio.physically_closed and peers[0].returned
        assert list(Path(target.root).rglob("*.wav")) == [stored]
        assert trial.finish() == ("PASS" if case == "pass" else "UNKNOWN")
