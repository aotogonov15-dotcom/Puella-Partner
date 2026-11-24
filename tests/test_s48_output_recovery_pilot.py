"""Supervisor-side evidence validation without a GUI, device or Native process."""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from app.llm.structured_reply import project_reply
from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate
from scripts import s48_output_recovery_pilot as trial


@pytest.fixture
def receipts(tmp_path):
    chat, evidence, workers = (tmp_path / name for name in ("chat", "evidence", "workers"))
    for folder in (chat / "conversations", evidence, workers):
        folder.mkdir(parents=True)
    scope = dict(paths=dict(normal_store=str(chat), evidence=str(evidence), worker_root=str(workers)),
                 reference=dict(character_id="s1-akari"), output=dict(device_id_sha256="a" * 64), phases=[])
    proof = dict(schema=trial.SCHEMA, execution_sha="b" * 40, scope_sha256=trial.SCOPE_SHA256,
                 bundle_sha256="c" * 64, launch=1, deadline=1200.0, slot="d" * 32, approved_on="2026-11-24",
                 lane_fingerprints=["a" * 64, "b" * 64], conditions=dict.fromkeys(trial.CONDITIONS, True))
    db = chat / "conversations/conversations.sqlite3"
    conversation = "e" * 32
    saved, plays, admissions = [], [], []
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE turns (conversation_id,turn_id,turn_seq,status,user_text,assistant_text)")
        connection.execute("CREATE TABLE normal_conversation_roles (conversation_id,character_id,role,main_id)")
        connection.execute("INSERT INTO normal_conversation_roles VALUES (?,?,'MAIN',?)",
                           (conversation, "s1-akari", conversation))
        for step in range(1, 4):
            turn, generation = str(step) * 32, str(step + 3) * 32
            segments = [dict(kind="narration", text="窓辺に立つ。"), dict(kind="speech", text=f"返答{step}です。")]
            scope["phases"].append(dict(step=step, segments=segments))
            projected = project_reply(canonical(dict(segments=segments)).decode("utf-8"))
            row = dict(scope_sha256=trial.SCOPE_SHA256, index=step, character="A", conversation_id=conversation,
                       turn_id=turn, generation=generation, seq=step, full_sha256=trial._digest(projected.text),
                       speech_sha256=trial._digest(projected.speech[0]))
            gate.write_once(evidence / f"saved-{step}.json", row)
            saved.append(row)
            connection.execute("INSERT INTO turns VALUES (?,?,?,'SUCCEEDED',?,?)",
                               (conversation, turn, step, f"自由入力{step}", projected.text))
            if step != 2:
                play = dict(clip=step, generation=generation, playback_id=str(step + 6) * 32,
                            wav_sha256=str(step) * 64, output_path_sha256=str(step + 3) * 64,
                            terminal="cancelled" if step == 1 else "completed", source_released=True, file_bytes=4044)
                plays.append(play)
                lane_index = len(plays) - 1
                lane, clip = trial.LANE_STEPS[lane_index]
                lane_sha = proof["lane_fingerprints"][lane_index]
                folder = workers / lane / "evidence"
                folder.mkdir(parents=True)
                frame_sha = str(step + 1) * 64
                frame = dict(frame_sha256=frame_sha, saved_sha256=trial._digest(row))
                generation = dict(clip=clip, frame_sha256=frame_sha, wav_sha256=play["wav_sha256"],
                                  output_path_sha256=play["output_path_sha256"], file_bytes=play["file_bytes"])
                gate.write_once(folder / f"parent-generate-{clip}.json", frame)
                gate.write_once(folder / f"child-generate-{clip}.json", frame)
                gate.write_once(folder / f"reference-generate-{clip}.json", generation)
                gate.write_once(folder / "lane-returned.json",
                                dict(schema="puella-s48-native-lane-return-v1", scope_sha256=trial.SCOPE_SHA256,
                                     plan=lane_sha, lane=lane, clips=[clip], generation_sha256=[trial._digest(generation)]))
                admissions.extend((("native", clip, dict(lane_sha256=lane_sha)),
                                   ("generate", clip, dict(frame_sha256=frame_sha)),
                                   ("play", clip, dict(playback_id=play["playback_id"], wav_sha256=play["wav_sha256"]))))
        connection.commit()
    closed = dict(schema=trial.SCHEMA, scope_sha256=trial.SCOPE_SHA256, bundle_sha256=proof["bundle_sha256"],
                  slot=proof["slot"], fixture_posts=3, saved_turns=saved, playbacks=plays,
                  storage_closed=True, audio_closed=True, player_closed=True, native_closed=True,
                  generated_wavs_absent=True, off_at_start=True, listener_heard_initial_speech=True,
                  listener_heard_new_speech=True, disconnect_initiated_during_playback=True, old_speech_absent_while_off=True,
                  disconnected_save=dict(step=2, endpoint_absent_from_acceptance_to_commit=True,
                                         synth_attempts=1, playback_attempts=1),
                  disconnect=dict(clip=1, playback_id=plays[0]["playback_id"], endpoint_absent=True, alternate_default=True,
                                  pcm_processed_us=500, pcm_duration_us=1500, progress_age_us=200,
                                  observation_order="endpoint_first", confirmation_delay_us=0),
                  reconnect_off=dict(device_id_sha256=scope["output"]["device_id_sha256"], elapsed_us=3_005_000,
                                     old_wav_absent=True, old_source_released=True, old_player_closed=True,
                                     old_worker_returned=True, playbacks_at_start=1, playbacks_at_end=1))
    for filename, key in (("disconnect", "disconnect"), ("disconnected-save", "disconnected_save"),
                          ("reconnect-off", "reconnect_off")):
        gate.write_once(evidence / (filename + ".json"), closed[key])
    gate.write_once(evidence / "listener.json", dict(initial_speech=True, new_speech=True,
                                                     disconnect_initiated_during_playback=True,
                                                     old_speech_absent_while_off=True))
    return scope, proof, closed, admissions


def test_receipt_requires_matching_isolated_database_and_phase_evidence(receipts):
    scope, proof, receipt, admissions = receipts
    trial._verify_receipt(scope, proof, receipt, trial.COUNTS, admissions)
    with closing(sqlite3.connect(scope["paths"]["normal_store"] + "/conversations/conversations.sqlite3")) as db:
        db.execute("UPDATE turns SET assistant_text='unconfirmed' WHERE turn_seq=2")
        db.commit()
    with pytest.raises(TtsWorkerError, match="sqlite"):
        trial._verify_receipt(scope, proof, receipt, trial.COUNTS, admissions)


@pytest.mark.parametrize(("section", "key", "value"),
                         [("disconnect", "pcm_processed_us", 1500),
                          ("disconnect", "confirmation_delay_us", 2_000_000),
                          ("disconnect", "observation_order", "unobserved"),
                          ("reconnect_off", "playbacks_at_end", 2),
                          ("reconnect_off", "elapsed_us", 2_999_999),
                          ("disconnected_save", "endpoint_absent_from_acceptance_to_commit", False)])
def test_missing_or_out_of_scope_evidence_cannot_pass(receipts, section, key, value):
    scope, proof, receipt, admissions = receipts
    receipt[section][key] = value
    with pytest.raises(TtsWorkerError):
        trial._verify_receipt(scope, proof, receipt, trial.COUNTS, admissions)


def test_gui_proof_is_one_launch_and_requires_exact_conditions(receipts):
    _, proof, _, _ = receipts
    assert trial._proof_valid(proof, proof["deadline"])
    for key, value in (("launch", 2), ("launch", True), ("lane_fingerprints", [[], []]),
                       ("deadline", proof["deadline"] + .1)):
        assert not trial._proof_valid(dict(proof, **{key: value}), proof["deadline"])
    refused = deepcopy(proof)
    refused["conditions"]["mocked_recovery_passed"] = False
    assert not trial._proof_valid(refused, proof["deadline"])


def test_native_and_listener_witnesses_are_required(receipts):
    scope, proof, receipt, admissions = receipts
    kind, clip, witness = admissions[2]
    admissions[2] = (kind, clip, dict(witness, wav_sha256="e" * 64))
    with pytest.raises(TtsWorkerError, match="native_evidence"):
        trial._verify_receipt(scope, proof, receipt, trial.COUNTS, admissions)
    admissions[2] = (kind, clip, witness)
    (trial.Path(scope["paths"]["evidence"]) / "listener.json").unlink()
    with pytest.raises(TtsWorkerError):
        trial._verify_receipt(scope, proof, receipt, trial.COUNTS, admissions)


def test_unknown_attempts_never_masquerade_as_not_run():
    assert trial._phase_status([("native", 1, {})]) == {"1": "UNKNOWN", "2": "NOT_RUN", "3": "NOT_RUN"}
    assert trial._phase_status(None) == dict.fromkeys(("1", "2", "3"), "UNKNOWN")


def test_listener_must_confirm_cutting_while_speech_was_audible(receipts):
    scope, proof, receipt, admissions = receipts
    receipt["disconnect_initiated_during_playback"] = False
    with pytest.raises(TtsWorkerError, match="gui_close_unknown"):
        trial._verify_receipt(scope, proof, receipt, trial.COUNTS, admissions)
