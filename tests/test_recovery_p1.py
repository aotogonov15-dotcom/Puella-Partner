"""P1 inventory/admission and original-Turn alias regressions (synthetic only)."""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from uuid import uuid4

import pytest

from app.services.emergency_disposition import state_records, state_key, publish_disposition
from app.services.emergency_files import EmergencyFiles
from app.services.emergency_interruption import records as interruption_records, freeze
from app.services.input_admission import InputDisposition
from app.services.recovery_workflow import interrupt_value, operate
from test_recovery_completion import backend, publish, run, restart, snapshot, A, CID
from test_persistent_startup import startup_product, wait_for


PROBE = Path(__file__).with_name("recovery_completion_probe.py")


def alias(env):
    return dict(key="input:1", kind="input", target=deepcopy(env.entry["target"]),
        request=dict(submission=1, revision=1, request_id=env.entry["request"]["request_id"],
                     accepted_at_us=env.initial.accepted_at_us), user=env.entry["user"],
        assistant=None, initial=None, terminal=None, state="ACCEPTED_WAIT")


def peer_source(directory):
    entry = dict(key="editor:7", kind="editor", target=None, request=dict(revision=7),
        user="synthetic unresolved peer", assistant=None, initial=None, terminal=None, state="UNSENT")
    (directory / "synthetic-input.json").write_text(json.dumps(dict(session=uuid4().hex,
        revision=1, entries=[entry])), encoding="utf-8")
    barrier = directory / "publication-barrier"
    barrier.touch()
    return entry, barrier


def publish_peer(directory):
    entry, barrier = peer_source(directory)
    result = subprocess.run([sys.executable, str(PROBE), "publish", str(directory), str(barrier)],
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    return entry, json.loads(result.stdout)["published"]


def restored_product(env, startup_product):
    env.initial_write()
    publish(env)
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    wait_for(lambda: ui.p.emergency.settled)
    assert ui.p.emergency.restore_recovery()
    wait_for(lambda: ui.p.emergency.recovery_ready and ui.p.emergency.settled)
    assert ui.p.emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    return ui


def db_turns(ui):
    with sqlite3.connect(ui.store.storage_location) as db:
        return db.execute("SELECT turn_id,turn_seq,status,terminal_op_id,terminal_at_us,user_text FROM turns ORDER BY turn_seq").fetchall()


def assert_unsent(ui):
    assert not ui.p.emergency.recovery_ready and not ui.s.sending_ready
    assert ui.provider.calls == []
    assert len(db_turns(ui)) == 1
    assert ui.window.message_input.text() == "synthetic blocked send"


@pytest.mark.parametrize("point", ["before_restore", "handoff", "after_ready", "before_admission"])
def test_peer_publication_never_reuses_old_inventory_through_actual_send(backend, startup_product, monkeypatch, point):
    env = backend
    if point in ("before_restore", "handoff"):
        env.initial_write()
        old_refs = publish(env)
        env.store.close()
        ui = startup_product(directory=env.root.parent)
        emergency = ui.p.emergency
        wait_for(lambda: emergency.settled)
        peer = []
        if point == "before_restore": peer.append(publish_peer(env.root.parent))
        else:
            finish = ui.p.core.finish_recovery
            def handoff(record, **kwargs):
                result = finish(record, **kwargs)
                if record["submission"].action is A.RESTORE and not peer:
                    peer.append(publish_peer(env.root.parent))
                return result
            monkeypatch.setattr(ui.p.core, "finish_recovery", handoff)
        assert emergency.restore_recovery()
        wait_for(lambda: emergency.settled and not emergency._promoting)
        assert not emergency.open_original()
        assert peer and not emergency.recovery_ready
        # Original success survives; added copy never receives restore/abandon consent.
        assert state_records(env.files)[state_key(Path(old_refs[0][0]), old_refs[0][1])]["state"] == "RESTORED"
        assert state_records(env.files)[state_key(env.files.root / peer[0][1], peer[0][0])]["state"] == "NEEDS_REVIEW"
    else:
        ui = restored_product(env, startup_product)
        emergency = ui.p.emergency
        selection = ui.p.binding.selection
        if point == "after_ready": publish_peer(env.root.parent)
        else:
            entered, release = Event(), Event()
            original = EmergencyFiles.locked
            @contextmanager
            def before_mutex(files):
                if files.root == env.files.root and emergency._admission_lease is not None and not entered.is_set():
                    entered.set()
                    assert release.wait(10)
                with original(files): yield
            monkeypatch.setattr(EmergencyFiles, "locked", before_mutex)
        ui.window.message_input.setText("synthetic blocked send")
        ui.window.send_current_message()
        intent = ui.p.editor._intent
        assert intent is not None and intent.receipt is None
        if point == "before_admission":
            try:
                wait_for(entered.is_set)
                publish_peer(env.root.parent)
            finally: release.set()
        wait_for(lambda: intent.receipt is not None and emergency.settled)
        assert intent.receipt.disposition is InputDisposition.REJECTED
        assert ui.p.binding.selection is selection
    ui.window.message_input.setText("synthetic blocked send")
    ui.window.send_current_message()
    wait_for(lambda: emergency.settled)
    assert_unsent(ui)
    assert db_turns(ui)[0][2] == "SUCCEEDED"
    # Retention is verified above. Explicitly edit this synthetic unsent value
    # before fixture AppClose; recovery copies keep their original disposition.
    ui.window.message_input.clear()


@pytest.mark.parametrize("revisions", [False, True])
def test_aliases_revisions_freeze_one_command_and_converge_after_restart(backend, revisions):
    env = backend
    env.initial_write()
    source = alias(env)
    path = env.files.publish(env.session, 1, [env.entry, source])
    refs = [(str(path), env.entry), (str(path), source)]
    assert all(s == "ABANDON_AUTHORIZED" for _, _, s in run(env, refs, A.ABANDON))
    command = next(iter(interruption_records(env.files).values()))["command"]
    if revisions:
        later = publish(env, revision=2)
        run(env, later, A.ABANDON)
        refs.extend(later)
    assert {json.dumps(s["interruption"], sort_keys=True) for s in state_records(env.files).values()} == {json.dumps(command, sort_keys=True)}
    restart(env)
    assert all(s == "ABANDONED" for _, _, s in run(env, refs, A.CHECK, automatic=True))
    row = snapshot(env)[1][0]
    assert row[0] == env.initial.turn_id.value and row[2:4] == (1, "INTERRUPTED")
    assert row[9:12] == (command["terminal_at_us"], command["terminal_op_id"], "unclean_exit")
    before = snapshot(env)
    restart(env)
    assert all(s == "ABANDONED" for _, _, s in run(env, refs, A.CHECK, automatic=True))
    assert snapshot(env) == before and next(iter(interruption_records(env.files).values()))["command"] == command


@pytest.mark.parametrize("loss", ["after_interruption_publish", "after_disposition_publish"])
def test_interruption_return_loss_never_regenerates_id_or_time(backend, monkeypatch, loss):
    env = backend
    env.initial_write()
    refs = publish(env)
    initialize = EmergencyFiles.__init__
    failed = []
    def init(files, *args, **kwargs):
        initialize(files, *args, **kwargs)
        def hook(event):
            if event == loss and not failed:
                failed.append(True)
                raise OSError("synthetic lost return")
        files.hook = hook
    monkeypatch.setattr(EmergencyFiles, "__init__", init)
    with pytest.raises(OSError): operate(env.backup, refs, A.ABANDON)
    frozen = next(iter(interruption_records(env.files).values()))["command"]
    run(env, refs, A.ABANDON)
    assert state_records(env.files)[state_key(Path(refs[0][0]), refs[0][1])]["interruption"] == frozen
    restart(env)
    assert run(env, refs, A.CHECK, automatic=True)[0][2] == "ABANDONED"
    assert next(iter(interruption_records(env.files).values()))["command"] == frozen


def test_alias_abandon_next_start_allows_real_continuation_and_qt_close(backend, startup_product):
    env = backend
    env.initial_write()
    env.files.publish(env.session, 1, [env.entry, alias(env)])
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    wait_for(lambda: ui.p.emergency.settled)
    assert ui.p.emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: ui.p.emergency.settled)
    assert not ui.p.emergency.recovery_ready and not ui.provider.calls
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.root.qt_disposed and ui.store.observe().physically_closed
    resumed = startup_product(directory=env.root.parent)
    wait_for(lambda: resumed.p.emergency.recovery_ready and resumed.p.emergency.settled)
    assert {s["state"] for s in state_records(env.files).values()} == {"ABANDONED"}
    assert resumed.p.emergency.open_original()
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.p.binding.selection.conversation.conversation_id == CID
    resumed.window.message_input.setText("synthetic continued after interruption")
    resumed.window.send_current_message()
    wait_for(lambda: len(resumed.provider.calls) == 1 and len(db_turns(resumed)) == 2
        and db_turns(resumed)[1][2] == "SUCCEEDED" and not resumed.p.core.observe().unresolved_logical_tickets
        and not resumed.p.adapter.observe_shutdown().progress_pending)
    rows = db_turns(resumed)
    assert len(rows) == 2 and rows[0][1:3] == (1, "INTERRUPTED") and rows[1][1:3] == (2, "SUCCEEDED")
    assert resumed.provider.calls[0].historical_pairs == ()
    resumed.close.request_close()
    wait_for(lambda: bool(resumed.quit_calls))
    assert resumed.root.qt_disposed and resumed.store.observe().physically_closed


def test_conflicting_acceptance_rejected_without_sharing_other_turn_command(backend):
    env = backend
    with env.files.locked():
        original = freeze(env.files, env.entry, existing=[], create=interrupt_value)
        conflicting = deepcopy(env.entry)
        conflicting["request"]["ticket"] = uuid4().hex
        with pytest.raises(ValueError): freeze(env.files, conflicting, existing=[], create=interrupt_value)
        other = deepcopy(env.entry)
        other["initial"]["turn_id"] = other["request"]["turn"] = "d" * 32
        independent = freeze(env.files, other, existing=[], create=interrupt_value)
    assert original["terminal_op_id"] != independent["terminal_op_id"]
    assert len(interruption_records(env.files)) == 2 and snapshot(env)[1] == []


def test_send_lease_serializes_peer_publication_until_formal_input_acceptance(backend, startup_product, monkeypatch):
    env = backend
    ui = restored_product(env, startup_product)
    emergency = ui.p.emergency
    verified, release = Event(), Event()
    import app.services.recovery_workflow as workflow
    original = workflow.inventory_certificate
    def hold(files, *args):
        value = original(files, *args)
        if emergency._admission_lease is not None and not verified.is_set():
            verified.set()
            assert release.wait(10)
        return value
    monkeypatch.setattr(workflow, "inventory_certificate", hold)
    publish_receipt = ui.p.admission._publish
    def accepted(*args, **kwargs):
        receipt = publish_receipt(*args, **kwargs)
        if receipt.disposition is InputDisposition.ACCEPTED:
            (env.root.parent / "admission-accepted").touch()
        return receipt
    monkeypatch.setattr(ui.p.admission, "_publish", accepted)
    ui.window.message_input.setText("synthetic admitted before publication")
    ui.window.send_current_message()
    intent = ui.p.editor._intent
    wait_for(verified.is_set)
    _, barrier = peer_source(env.root.parent)
    child = subprocess.Popen([sys.executable, str(PROBE), "publish-after-admission", str(env.root.parent), str(barrier)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        wait_for(lambda: (env.root.parent / "publication-attempted").exists())
        assert intent.receipt is None and not ui.provider.calls
        release.set()
        wait_for(lambda: intent.receipt is not None and child.poll() is not None)
        output, error = child.communicate(timeout=10)
        assert child.returncode == 0, error
        assert json.loads(output)["published"]
        assert intent.receipt.disposition is InputDisposition.ACCEPTED
        wait_for(lambda: len(ui.provider.calls) == 1 and len(db_turns(ui)) == 2
            and db_turns(ui)[1][2] == "SUCCEEDED" and not ui.p.core.observe().unresolved_logical_tickets
            and not ui.p.adapter.observe_shutdown().progress_pending)
        assert len(db_turns(ui)) == 2
        # The next explicit send must see the newly published responsibility.
        ui.window.message_input.setText("synthetic second blocked send")
        ui.window.send_current_message()
        next_intent = ui.p.editor._intent
        wait_for(lambda: next_intent.receipt is not None and emergency.settled)
        assert next_intent.receipt.disposition is InputDisposition.REJECTED
        assert not emergency.recovery_ready and len(ui.provider.calls) == 1 and len(db_turns(ui)) == 2
        ui.window.message_input.clear()
    finally:
        release.set()
        child.communicate(timeout=15)


@pytest.mark.parametrize("fence", ["rescan", "close", "view"])
def test_admission_ready_notification_cannot_outlive_generation_or_appclose(backend, startup_product, monkeypatch, fence):
    env = backend
    ui = restored_product(env, startup_product)
    emergency = ui.p.emergency
    entered, release = Event(), Event()
    import app.services.recovery_workflow as workflow
    original = workflow.inventory_certificate
    def hold(files, *args):
        value = original(files, *args)
        if emergency._admission_lease is not None and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return value
    monkeypatch.setattr(workflow, "inventory_certificate", hold)
    ui.window.message_input.setText("synthetic frozen send")
    ui.window.send_current_message()
    intent = ui.p.editor._intent
    wait_for(entered.is_set)
    assert intent.receipt is None
    if fence == "rescan": emergency.rescan()
    elif fence == "close":
        ui.window.message_input.clear()
        ui.close.request_close()
        assert not ui.quit_calls and not ui.root.qt_disposed and not emergency.settled
    else:
        selected = ui.p.binding.selection
        old_revision = ui.s._view_revision
        ui.s.stack.setCurrentWidget(ui.s.panel)
        ui.s.reconcile_navigation()
        assert ui.p.binding.selection is selected and ui.s._view_revision != old_revision
    release.set()
    wait_for(lambda: intent.receipt is not None)
    assert intent.receipt.disposition is InputDisposition.REJECTED and not ui.provider.calls
    assert len(db_turns(ui)) == 1
    if fence == "close":
        wait_for(lambda: bool(ui.quit_calls))
        assert ui.root.qt_disposed and ui.store.observe().physically_closed
    else:
        wait_for(lambda: emergency.recovery_ready and emergency.settled)
        assert ui.window.message_input.text() == "synthetic frozen send"
        ui.window.message_input.clear()


def test_isolated_abandon_contenders_share_one_turn_interruption(backend):
    env = backend
    env.initial_write()
    source = alias(env)
    first = env.files.publish(env.session, 1, [env.entry, source])
    run(env, [(str(first), env.entry), (str(first), source)], A.ABANDON)
    env.files.publish(env.session, 2, [env.entry, source])
    env.store.close()
    barrier = env.root.parent / "abandon-contender-barrier"
    children = [subprocess.Popen([sys.executable, str(PROBE), "ABANDON", str(env.root.parent), str(barrier)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    barrier.touch()
    for child in children:
        output, error = child.communicate(timeout=30)
        assert child.returncode == 0, error
        result = json.loads(output)
        assert result["closed"] and set(result["codes"]) == {"ABANDON_AUTHORIZED"}
    frozen = next(iter(interruption_records(env.files).values()))["command"]
    assert all(s["interruption"] == frozen for s in state_records(env.files).values())
    restart(env)
    recovery, issues = env.files.scan(env.backup.session)
    assert not issues
    refs = [(str(p), e) for p, v in recovery for e in v["entries"]]
    assert all(s == "ABANDONED" for _, _, s in run(env, refs, A.CHECK, automatic=True))
    assert len(snapshot(env)[1]) == 1


def test_open_normal_source_seal_alone_cannot_promote_store(backend):
    env = backend
    env.initial_write()
    env.store.write_terminal_turn(env.terminal).future.result(10)
    refs = publish(env)
    restart(env)
    with env.files.locked():
        record = env.core.prepare_recovery(A.OPEN_NORMAL, refs[0][1])
        env.core.seal_recovery(record, env.files, Path(refs[0][0]), refs[0][1])
        env.core.submit_recovery(record)
        assert record["submission"].returned.wait(10)
        result = env.store.collect_recovery(record["submission"], record["token"])
        assert result.code == "INVENTORY_UNCONFIRMED" and env.store.phase.value == "RECOVERY"
        assert env.core.finish_recovery(record, disposition_confirmed=True)


def test_interruption_quota_failure_keeps_pending_body_and_reuses_after_capacity_returns(backend, monkeypatch):
    env = backend
    env.initial_write()
    refs = publish(env)
    before = snapshot(env)
    import app.services.emergency_interruption as registry
    from app.services.emergency_files import EmergencyQuotaExceeded
    with monkeypatch.context() as patch:
        patch.setattr(registry, "STATE_QUOTA", 65536)
        with pytest.raises(EmergencyQuotaExceeded): operate(env.backup, refs, A.ABANDON)
    assert snapshot(env) == before and interruption_records(env.files) == {}
    assert env.files.read(Path(refs[0][0]))["entries"][0] == refs[0][1]
    assert run(env, refs, A.ABANDON)[0][2] == "ABANDON_AUTHORIZED"


def test_legacy_conflicting_interruption_aliases_do_not_write_or_block_unrelated_confirmation(backend):
    env = backend
    # A separate, already saved Conversation is unrelated to the disputed Turn.
    from app.models.conversation import ConversationId, TurnId, TurnState
    from app.models.conversation_create import CreateConversationCommand
    from app.models.conversation_initial import InitialTurnCommand
    from app.models.conversation_terminal import TerminalTurnCommand
    from app.services.emergency_backup import command_value
    cid, tid = ConversationId("d" * 32), TurnId("e" * 32)
    env.store.create_conversation(CreateConversationCommand(env.store.store_id, cid, "test", 100)).future.result(10)
    initial = InitialTurnCommand(env.store.store_id, cid, "test", tid, 101, "synthetic other", 15, "recent-pairs-v1", "1" * 64)
    sub = env.store.write_initial_turn(initial)
    sub.future.result(10)
    env.store.collect_initial_history_input(sub.attempt_id)
    terminal = TerminalTurnCommand(env.store.store_id, cid, "test", tid, "f" * 32, TurnState.SUCCEEDED, 200,
        None, "synthetic answer", 16, "2" * 64)
    env.store.write_terminal_turn(terminal).future.result(10)
    other = deepcopy(env.entry)
    other.update(key="turn:" + tid.value, target=dict(store=env.store.store_id, character="test", conversation=cid.value),
        request=dict(session=uuid4().hex, ticket=uuid4().hex, turn=tid.value, request_id="other-request"),
        user=initial.user_text, assistant=terminal.assistant_text, initial=command_value(initial), terminal=command_value(terminal))
    env.initial_write()
    first = publish(env)
    second = publish(env, revision=2)
    saved = publish(env, other, revision=3)
    for path, entry in first + second:
        publish_disposition(env.files, Path(path), entry, "ABANDON_AUTHORIZED", expected_generation=0,
            interruption=interrupt_value(entry), authorized_session=env.backup.session)
    before = snapshot(env)
    restart(env)
    outcomes = operate(env.backup, first + second + saved, A.CHECK, automatic=True)
    assert [o[3] for o in outcomes] == ["NEEDS_REVIEW", "NEEDS_REVIEW", "DB_ALREADY_SAVED"]
    for record, _, confirmed, _ in outcomes:
        if confirmed: assert env.core.finish_recovery(record, disposition_confirmed=True)
    assert snapshot(env) == before and interruption_records(env.files) == {}
    assert state_records(env.files)[state_key(Path(saved[0][0]), saved[0][1])]["state"] == "DB_ALREADY_SAVED"


def test_resolved_copy_prune_retains_frozen_interruption_identity(backend, monkeypatch):
    env = backend
    env.initial_write()
    refs = publish(env)
    run(env, refs, A.ABANDON)
    restart(env)
    run(env, refs, A.CHECK, automatic=True)
    frozen = next(iter(interruption_records(env.files).values()))
    before = snapshot(env)
    from app.services import emergency_disposition as disposition
    monkeypatch.setattr(disposition, "publisher_identity", lambda _pid: None)
    def confirm(path, entry, _state):
        return run(env, [(str(path), entry)], A.CHECK, automatic=True)[0][2] == "ABANDONED"
    removed = disposition.prune(env.files, current_session=env.backup.session, confirm=confirm, now_us=2**62)
    assert removed == (Path(refs[0][0]).name,)
    assert snapshot(env) == before and next(iter(interruption_records(env.files).values())) == frozen
    assert env.files.identity_context().observation.complete


def test_lost_abandon_result_does_not_authorize_identical_additional_copy(backend, monkeypatch):
    env = backend
    env.initial_write()
    original = publish(env)
    initialize = EmergencyFiles.__init__
    lost = []
    def init(files, *args, **kwargs):
        initialize(files, *args, **kwargs)
        def hook(event):
            if event == "after_disposition_publish" and not lost:
                lost.append(True)
                raise OSError("synthetic disposition return loss")
        files.hook = hook
    monkeypatch.setattr(EmergencyFiles, "__init__", init)
    with pytest.raises(OSError): operate(env.backup, original, A.ABANDON)
    old_record = next(r for r in env.core._recovery_records.values() if not r["done"])
    assert old_record["submission"].result.code == "ABANDON_AUTHORIZED"
    added = publish(env, revision=2)  # identical body/target/Turn, different source generation
    outcomes = operate(env.backup, added, A.CHECK, automatic=True)
    assert outcomes[0][0] is not old_record and outcomes[0][0]["submission"].action is A.CHECK
    assert outcomes[0][1].code == "PENDING" and outcomes[0][3] == "NEEDS_REVIEW"
    assert env.core.finish_recovery(outcomes[0][0], disposition_confirmed=True)
    states = state_records(env.files)
    assert states[state_key(Path(original[0][0]), original[0][1])]["state"] == "ABANDON_AUTHORIZED"
    assert states[state_key(Path(added[0][0]), added[0][1])]["state"] == "NEEDS_REVIEW"
    assert not old_record["done"]
    # Only exact old consent recovers the old return. New copy needs a new user action.
    run(env, original, A.ABANDON)
    assert old_record["done"]
    run(env, added, A.ABANDON)
    assert len(interruption_records(env.files)) == 1
    restart(env)
    assert all(s == "ABANDONED" for _, _, s in run(env, original + added, A.CHECK, automatic=True))


def test_other_copy_disposition_cannot_finish_original_source_handoff(backend):
    env = backend
    env.initial_write()
    original = publish(env)
    outcomes = operate(env.backup, original, A.ABANDON)
    record = outcomes[0][0]
    old_proof = record["disposition"]
    added = publish(env, revision=2)
    other_proof = publish_disposition(env.files, Path(added[0][0]), added[0][1], "ABANDON_AUTHORIZED",
        expected_generation=0, interruption=old_proof["interruption"], authorized_session=env.backup.session)
    record["disposition"] = other_proof  # synthetic misrouted durable readback
    assert not env.core.finish_recovery(record, disposition_confirmed=True)
    assert not record["done"] and env.core.observe().unresolved_logical_tickets == 1
    assert record["submission"].source_payload
    record["disposition"] = old_proof
    assert env.core.finish_recovery(record, disposition_confirmed=True)
    assert env.core.observe().unresolved_logical_tickets == 0
