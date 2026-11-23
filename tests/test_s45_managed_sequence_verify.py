"""Read-only S45 verification refusals without a live worker or audio device."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from app.normal.tts_worker import TtsWorkerError
from app.services.store_exclusive import ExclusiveOwner, OwnershipError
from app.s11 import gate, managed_sequence_verify as verifier
from app.s11.evidence import record_bytes
from app.s11.managed_sequence_gate import CLIP_TURNS, RESULT_PREFIX, TURNS
from test_s38_reference_gui import reference_plan
from test_s45_managed_sequence_operator import sequence_plan


@pytest.mark.parametrize("problem", ["owned", "journal", "wal_mode"])
def test_refuses_before_opening_sqlite(tmp_path, monkeypatch, problem):
    path = tmp_path / "chat" / "conversations" / "conversations.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        if problem == "wal_mode":
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("CREATE TABLE fixture (value TEXT)")
    owner = ExclusiveOwner(path)
    if problem == "owned":
        owner.acquire()
    if problem == "journal":
        path.with_name(path.name + "-journal").touch()

    def forbidden_open(*args, **kwargs):
        pytest.fail("SQLite opened before ownership and rollback-journal preflight")

    monkeypatch.setattr(sqlite3, "connect", forbidden_open)
    try:
        with pytest.raises(OwnershipError if problem == "owned" else TtsWorkerError):
            verifier._closed_store(SimpleNamespace(root=tmp_path))
    finally:
        owner.release()


@pytest.mark.parametrize("changes", [
    {},
    {"due_at": 13.0, "observed_at": 13.0},
    {"observed_at": 13.0},
    {"observed_at": 15.5},
    {"action": "stop"},
    {"playback_id": "b" * 32},
    {"pcm_processed_us": 2_000_000},
    {"pcm_processed_us": 2_000_001},
    {"pcm_processed_us": -1},
    {"pcm_processed_us": 1_200_000.0},
    {"pcm_processed_us": False},
    {"pcm_duration_us": 2_000_000.0},
    {"pcm_duration_us": True},
])
def test_switch_receipt_uses_exact_playback_and_all_positive_observations(changes):
    plan = SimpleNamespace(fingerprint="0" * 64)
    playback = "a" * 32
    action = dict(plan=plan.fingerprint, index=2, action="switch", playback_id=playback,
                  observed_at=14.25, due_at=14.0, pcm_processed_us=1_200_000, pcm_duration_us=2_000_000) | changes

    def verify():
        return verifier._action(lambda name: action, plan, 2, playback, 11.0, 13.0,
                                [11.0, 12.0, 15.0, 16.0])

    if changes:
        with pytest.raises(TtsWorkerError, match=verifier.CODE):
            verify()
    else:
        assert verify() == 14.25


@pytest.mark.parametrize("problem", [None, "lost_narration", "cross_branch", "wrong_selected"])
def test_closed_transcript_requires_each_full_fixed_response_in_its_own_conversation(sequence_plan, problem):
    plan = sequence_plan
    main, sub = "a" * 32, "b" * 32
    durable = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE conversations (conversation_id TEXT PRIMARY KEY, character_id TEXT, state TEXT,
                                        next_turn_seq INTEGER);
            CREATE TABLE normal_conversation_roles (role TEXT, conversation_id TEXT REFERENCES conversations,
                                                     character_id TEXT, main_id TEXT REFERENCES conversations);
            CREATE TABLE normal_conversation_navigation (character_id TEXT,
                                                         conversation_id TEXT REFERENCES conversations, selected INT);
            CREATE TABLE turns (conversation_id TEXT REFERENCES conversations, turn_id TEXT, turn_seq INTEGER,
                                status TEXT, user_text TEXT, assistant_text TEXT);
        """)
        for role, conversation, next_seq in (("MAIN", main, 4), ("SUB", sub, 2)):
            db.execute("INSERT INTO conversations VALUES (?, ?, 'LIVE', ?)",
                       (conversation, plan.character_id, next_seq))
            db.execute("INSERT INTO normal_conversation_roles VALUES (?, ?, ?, ?)",
                       (role, conversation, plan.character_id, main))
        db.execute("INSERT INTO normal_conversation_navigation VALUES (?, ?, 1)",
                   (plan.character_id, sub if problem == "wrong_selected" else main))
        for index, ((role, user, _), response, seq) in enumerate(
                zip(TURNS, plan.responses, (1, 1, 2, 3), strict=True), 1):
            conversation = main if role == "MAIN" else sub
            turn = f"{index:032x}"
            durable.append((role, conversation, turn, seq))
            if index == 2 and problem == "cross_branch":
                conversation = main
            if index == 1 and problem == "lost_narration":
                response = "「おかえりなさい。」「続きを始めましょう。」"
            db.execute("INSERT INTO turns VALUES (?, ?, ?, 'SUCCEEDED', ?, ?)",
                       (conversation, turn, seq, user, response))
        if problem is not None:
            with pytest.raises(TtsWorkerError, match=verifier.CODE):
                verifier._db_rows(db, plan)
        else:
            assert verifier._db_rows(db, plan) == durable


@pytest.mark.parametrize("problem", [None, "misbound_body", "mismatched_closure", "noncanonical_record",
                                     "different_events", "different_wav", "different_close_wait"])
def test_published_pass_binds_both_canonical_records_to_the_verified_body(sequence_plan, monkeypatch, problem):
    plan = sequence_plan
    root = Path(plan.root) / "evidence"
    root.mkdir(parents=True)
    digest, count = "a" * 64, len(CLIP_TURNS)
    events = [dict(kind="started", playback_id="1" * 32, outcome="")]
    wav = [dict(file_bytes=100, sha256="f" * 64)]
    checked = (digest, events, wav, False)
    audits = []

    def body(plan, live, *, published):
        audits.append(published)
        return checked

    monkeypatch.setattr(verifier, "_run_evidence", body)
    confirmed = verifier.verify_sequence_body(plan, live=False)
    assert confirmed == checked and audits == [False]
    common = dict(plan=plan.fingerprint, state="PASS", failure=None, deadline_exceeded=False,
                  counts=verifier.COUNTS, close_wait_observed=problem == "different_close_wait", sink_receipts=count,
                  real_playback=0, simulated_playback_started=count,
                  playback_events=[] if problem == "different_events" else events,
                  confirmed_evidence_sha256="b" * 64 if problem == "misbound_body" else digest)
    closure = dict(common, schema=RESULT_PREFIX + "-closure-v1", evidence_failed=False,
                   controller_closed=True, storage_closed=True, audio_closed=True)
    result = dict(common, schema=RESULT_PREFIX + "-result-v1", live=False, normal_exit=True, owner_retained=False,
                  synthetic_generation_count=len(TURNS), accepted_turns=len(TURNS),
                  wav_metadata=[] if problem == "different_wav" else wav,
                  closure_sha256=sha256(record_bytes(closure)).hexdigest())
    if problem == "mismatched_closure":
        closure["sink_receipts"] = 4
    gate.write_once(root / "closure.json", closure)
    if problem == "noncanonical_record":
        (root / "result.json").write_bytes(b" " + record_bytes(result))
    else:
        gate.write_once(root / "result.json", result)
    operator_result = dict(result, closure=closure)
    if problem is None:
        assert verifier.verify_published_sequence(plan, operator_result, confirmed=confirmed) == (result, closure)
    else:
        with pytest.raises(TtsWorkerError, match=verifier.CODE):
            verifier.verify_published_sequence(plan, operator_result, confirmed=confirmed)
    assert audits == [False]
    if problem is not None:
        with pytest.raises(TtsWorkerError, match=verifier.CODE):
            verifier.verify_managed_sequence(plan, operator_result)
    else:
        assert verifier.verify_managed_sequence(plan, operator_result) == (result, closure)
