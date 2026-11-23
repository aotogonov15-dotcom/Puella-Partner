"""S27の実NormalWindow操作を、模擬Native＋無音playerだけで検証する。"""
from dataclasses import replace
from datetime import date
from hashlib import sha256
import io
import json
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer, QObject, Signal

from app.normal.irodori_launch import synthetic_launch_spec, canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import evidence, gate, gui_gate, gui_operator as gui
from app.s11.entry import child_session
from app.s11.transport import modelled_peer_factory
from test_s11_operator import no_live_io, rows

physical_builder = gui._physical_player


@pytest.fixture(autouse=True)
def no_physical_player(no_live_io, monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("S27 Fake regression forbids physical multimedia")
    monkeypatch.setattr(gui, "_physical_player", denied)
    monkeypatch.setattr(gui._QtPlayer, "_ensure", denied)
    monkeypatch.setattr(gui, "_qt_device_snapshot", denied)
    monkeypatch.setattr(gui_gate, "approved_gui_run", denied)


@pytest.fixture
def trial(tmp_path):
    counter = []
    def make(clock=monotonic):
        root = tmp_path / ("gui-" + str(len(counter)))
        launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"),
                         work_root=str(root / "runtime"))
        plan = gui_gate.GuiPlaybackPlan(gate.TrialPlan(launch, str(root), (),
            dict(name="synthetic GPU", uuid="synthetic-uuid", pci_bus_id="synthetic-pci")), "01")
        session = gate.TrialSession(plan, clock=clock)
        session.initialize()
        counter.append(session)
        return session
    return make


def approval(plan, **changes):
    return gui_gate.ApprovedGuiPlayback(**(dict(execution_sha="a" * 40,
        plan_sha256=plan.fingerprint, approved_on=date.today(), sony_personal_risk_accepted=True,
        gpu_metadata_confirmed=True, runtime_inventory_reviewed=True,
        local_runtime_network_trust_accepted=True, independent_review_passed=True,
        real_playback_approved=True, output_device_confirmed=True) | changes))


def drive(qapp, session, *, player=None, peer_factory=None, action=None, devices=None, operator_type=gui._GuiOperator):
    player = player or gui.RecordingPlayer()
    devices = devices or ["01", ["01"]]
    operator = operator_type(session,
        peer_factory or (lambda spec: modelled_peer_factory(session, spec)),
        lambda _: player, lambda: (devices[0], devices[1]))
    stage = [0]
    failures = []
    timer = QTimer()
    timer.setInterval(2)
    timeout = monotonic() + 8
    def tick():
        try:
            c, w = operator.controller, operator.window
            if c is None or w is None:
                return
            if action and action(operator, stage):
                return
            if c.closing:
                return
            if stage[0] == 0 and c.idle_boundary() and w.main_button.isEnabled():
                w.main_button.click()
                stage[0] = 1
            elif stage[0] == 1 and c.idle_boundary() and c.main_count == 1:
                w.audio_toggle_button.click()
                stage[0] = 2
            elif stage[0] == 2 and c.audio_ready:
                w.send_button.click()
                stage[0] = 3
            elif stage[0] == 3 and c.completed_before_close:
                w.audio_toggle_button.click()
                stage[0] = 4
            elif stage[0] == 4 and c.audio.physically_closed:
                w.close_button.click()
                stage[0] = 5
            if monotonic() > timeout:
                raise AssertionError("Fake GUI driver timed out at " + str(stage[0]))
        except BaseException as error:
            failures.append(error)
            operator.fail("test_driver_failed")
    timer.timeout.connect(tick)
    timer.start()
    try:
        result = operator.run()
    finally:
        timer.stop()
    assert not failures, failures
    return result, operator, player


def test_normal_window_one_main_one_send_native_and_recorded_playback(qapp, trial):
    session = trial()
    result, op, player = drive(qapp, session)
    assert result["state"] == "PASS"
    assert result["real_playback"] == 0 and result["subjective_hearing"] == "UNCONFIRMED"
    assert result["schema"] == "puella-s27-gui-result-v1"
    assert result["closure"]["schema"] == "puella-s27-gui-closure-v1"
    committed, closure = evidence.verify_pass_evidence(session.plan, result)
    assert committed["playback_events"] == closure["playback_events"] == result["playback_events"]
    assert result["counts"] == dict(start=1, worker=1, preload=1, claim_character=1,
                                    generate=1, playback=1, shutdown=1)
    assert result["main_count"] == result["accepted_turns"] == result["sink_receipts"] == 1
    assert [e["kind"] for e in result["playback_events"]] == ["admitted", "started", "terminal", "released"]
    assert rows(session) == [("SUCCEEDED", session.plan.user, session.plan.assistant)]
    assert op.controller.storage.physically_closed and op.controller.audio.physically_closed
    assert player.physically_closed and not list(Path(session.plan.root).rglob("*.wav"))
    assert not op.controller.send(session.plan.user)
    assert not op.controller.enable_audio() and not op.controller.create_main()


@pytest.mark.parametrize("index, changes", [
    (2, {"outcome": "error"}),
    (3, {"playback_id": "foreign-playback"}),
    (1, {"kind": "released"}),
    (0, {"playback_id": ""}),
    (1, {"extra": True}),
])
def test_pass_evidence_rejects_consistent_invalid_playback_snapshot(qapp, trial, index, changes):
    session = trial()
    produced, _, _ = drive(qapp, session)
    assert produced["state"] == "PASS"

    events = [event.copy() for event in produced["playback_events"]]
    events[index].update(changes)
    closure = dict(produced["closure"], playback_events=events)
    closure_raw = evidence.record_bytes(closure)
    forged = {key: value for key, value in produced.items() if key != "closure"}
    forged.update(playback_events=events, closure_sha256=sha256(closure_raw).hexdigest())
    root = Path(session.plan.root) / "evidence"
    (root / "closure.json").write_bytes(closure_raw)
    (root / "result.json").write_bytes(evidence.record_bytes(forged))

    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(session.plan, dict(forged, closure=closure))


@pytest.mark.parametrize("live", [False, True])
def test_ready_audio_wording_renders_fake_and_mocked_live_modes(qapp, trial, monkeypatch, live):
    from app.normal.controller import NormalController
    observed = []
    def action(op, stage):
        c, w = op.controller, op.window
        if stage[0] == 2 and c.audio_ready and not observed:
            original = "Fake確認音：READY（実TTSではありません）。"
            assert NormalController.audio_message.fget(c) == original
            # Only the presentation sees a live-shaped session. The actual
            # trial, peer and player remain synthetic and never gain admission.
            with monkeypatch.context() as view:
                view.setattr(c, "session", SimpleNamespace(live=live, failure="", expired=False))
                view.setattr(c, "irodori_status", "限定試験表示" if live else c.irodori_status)
                w.render()
                expected = ("S27限定音声：READY。" if live else
                            "無音Fake：READY（実TTSではありません）。")
                assert c.audio_message == expected
                assert expected in w.audio_status.text()
                assert ("S27限定音声" if live else "無音Fake") + "：有効／READY" in w.audio_status.text()
                if live:
                    assert "実TTSではありません" not in w.audio_status.text()
                    assert "Fake" not in w.audio_status.text()
            assert NormalController.audio_message.fget(c) == original
            observed.append(True)
        return False
    result, _, _ = drive(qapp, trial(), action=action)
    assert result["state"] == "PASS" and observed


def test_controller_and_normal_controls_seal_provider_settings_characters_and_extra_turns(qapp, trial):
    observed = []
    def action(op, stage):
        c, w = op.controller, op.window
        if stage[0] == 2 and c.audio_ready and not observed:
            assert not w.provider_box.isEnabled() and not w.character_box.isEnabled()
            assert not w.sub_button.isEnabled() and not w.manage_button.isEnabled()
            assert not w.settings_group.isEnabled() and w.editor.isReadOnly()
            assert not c.set_mode("openai") and not c.enable_api()
            assert not c.apply_preferences(c.preferences)
            assert not c.configure_audio_backend("fake")
            assert not c.configure_irodori(c.plan.launch)
            assert not c.create_sub("extra") and not c.create_main()
            assert not c.select_character("other") and not c.send("other")
            observed.append(True)
        return False
    result, _, _ = drive(qapp, trial(), action=action)
    assert result["state"] == "PASS" and observed


@pytest.mark.parametrize("devices", [["02", ["01", "02"]], ["01", []], ["01", ["01", "01"]]])
def test_missing_wrong_or_ambiguous_device_aborts_before_worker(qapp, trial, devices):
    result, op, _ = drive(qapp, trial(), devices=devices)
    assert result["state"] == "UNKNOWN" and result["failure"] == "s27_output_device_changed"
    assert result["counts"].get("worker", 0) == result["counts"]["generate"] == 0
    assert op.controller.storage.physically_closed


def test_device_changes_at_final_start_gate_spends_once_without_start(qapp, trial):
    session = trial()
    devices = ["01", ["01"]]
    class Changed(gui.RecordingPlayer):
        def play(self, path, *, playback_id, start_authorized):
            devices[0] = "02"
            return super().play(path, playback_id=playback_id, start_authorized=start_authorized)
    result, op, player = drive(qapp, session, player=Changed(), devices=devices)
    assert result["state"] == "UNKNOWN" and result["counts"]["playback"] == 1
    assert not any(e["kind"] == "started" for e in result["playback_events"])
    assert op.controller.storage.physically_closed and player.physically_closed


@pytest.mark.parametrize("operation", ["stop", "disable", "close"])
def test_cancel_at_final_start_gate_never_starts_or_retries(qapp, trial, operation):
    holder = []
    class Cancel(gui.RecordingPlayer):
        def play(self, path, *, playback_id, start_authorized):
            op = holder[0]
            if operation == "stop": op.window.stop_button.click()
            elif operation == "disable": op.window.audio_toggle_button.click()
            else: op.window.close_button.click()
            return super().play(path, playback_id=playback_id, start_authorized=start_authorized)
    def action(op, stage):
        if not holder: holder.append(op)
        return False
    result, op, _ = drive(qapp, trial(), player=Cancel(), action=action)
    assert result["state"] == "UNKNOWN" and result["counts"]["playback"] == 1
    assert not any(e["kind"] == "started" for e in result["playback_events"])
    assert result["counts"]["generate"] == 1 and result["closure"]["counts"]["shutdown"] == 1
    assert op.controller.storage.physically_closed


class HeldPlayer(gui.RecordingPlayer):
    def __init__(self):
        super().__init__()
        self.id = None
        self.release = False
        self.stopped = False
    def play(self, path, *, playback_id, start_authorized):
        if not start_authorized(): return False
        self.id = playback_id
        self.events.append(("started", playback_id, ""))
        return True
    def stop(self):
        if self.id and not self.stopped:
            self.stopped = True
            self.events.append(("terminal", self.id, "cancelled"))
    def poll(self):
        if self.id and self.release:
            self.events.append(("released", self.id, ""))
            self.id = None
        return super().poll()
    def is_quiescent(self): return self.id is None
    @property
    def physically_closed(self): return self.closed and self.is_quiescent()


def test_playing_stop_retains_source_and_db_until_late_release(qapp, trial):
    session = trial()
    result_path = Path(session.plan.root) / "evidence" / "result.json"
    player = HeldPlayer()
    observed = []
    def action(op, stage):
        if player.id and not player.stopped:
            op.window.stop_button.click()
        elif player.stopped and not player.release:
            assert not op.controller.storage.physically_closed
            assert op.controller.audio._player is op.sink
            assert not op.sink.receipts
            if not result_path.exists():
                return True
            assert not (result_path.parent / "closure.json").exists()
            observed.append(result_path.read_bytes())
            player.release = True
        return False
    result, op, _ = drive(qapp, session, player=player, action=action)
    assert observed and result["state"] == "UNKNOWN"
    assert result["failure"] == "s27_operator_stopped"
    assert result["sink_receipts"] == 0 and op.controller.storage.physically_closed
    assert result_path.read_bytes() == observed[0]
    first = json.loads(observed[0])
    assert first["schema"] == "puella-s27-gui-result-v1" and first["owner_retained"]
    assert "closure_sha256" not in first and first["state"] == "UNKNOWN"
    assert all(event["kind"] != "released" for event in first["playback_events"])
    closure = json.loads((result_path.parent / "closure.json").read_bytes())
    assert closure == result["closure"] and closure["playback_events"][-1]["kind"] == "released"
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(session.plan, result)


def test_evidence_io_failure_does_not_drop_same_player_or_db(qapp, trial, monkeypatch):
    write = gui.write_once
    def fail_player(path, value):
        if Path(path).name.startswith("player-"):
            raise OSError("synthetic evidence failure")
        return write(path, value)
    monkeypatch.setattr(gui, "write_once", fail_player)
    result, op, player = drive(qapp, trial())
    assert result["state"] == "UNKNOWN" and result["failure"] == "s11_evidence_failed"
    assert op.controller.storage.physically_closed and player.physically_closed
    assert result["counts"]["generate"] == result["counts"]["playback"] == 1
    assert result["closure"]["evidence_failed"]


def test_gui_final_result_publication_failure_leaves_only_provisional_closure(
        qapp, trial, monkeypatch):
    session = trial()
    root = Path(session.plan.root) / "evidence"
    publish = evidence._publish
    def fail_final_result(staging, path):
        if path.name == "result.json":
            assert (root / "closure.json").is_file() and not path.exists()
            raise OSError("synthetic final result publication failure")
        publish(staging, path)
    monkeypatch.setattr(evidence, "_publish", fail_final_result)
    result, op, player = drive(qapp, session)
    assert result["state"] == "UNKNOWN" and result["failure"] == "s11_evidence_failed"
    assert op.controller.storage.physically_closed and player.physically_closed
    assert result["closure"] == json.loads((root / "closure.json").read_bytes())
    assert not (root / "result.json").exists() and not list(root.glob("*.pending"))
    assert rows(session) == [("SUCCEEDED", session.plan.user, session.plan.assistant)]
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(session.plan, result)


@pytest.mark.parametrize("fault", ["false", "exception"])
def test_known_player_start_failure_immediately_closes_without_deadline(qapp, trial, fault):
    class Failed(gui.RecordingPlayer):
        def play(self, *args, **kwargs):
            if fault == "exception": raise RuntimeError("synthetic backend allocation failure")
            return False
    result, op, _ = drive(qapp, trial(), player=Failed())
    assert result["state"] == "UNKNOWN" and result["failure"] == "s27_playback_start_failed"
    assert not result["deadline_exceeded"] and op.controller.storage.physically_closed


def test_orphan_output_construction_failure_waits_for_qobject_destroyed(qapp, trial):
    class Output(QObject):
        deviceChanged = Signal()
        def device(self): return self
        def id(self): return b"\x01"
    held = []
    class Failed(gui.RecordingPlayer):
        def play(self, *args, **kwargs):
            output = Output(qapp)
            held.append(output)
            op.binding.register_output(output)
            raise RuntimeError("synthetic AudioPlayer constructor failure")
    def action(operator, stage):
        nonlocal op
        op = operator
        return False
    op = None
    result, op, _ = drive(qapp, trial(), player=Failed(), action=action)
    assert result["state"] == "UNKNOWN" and held
    assert not op.binding.outputs and op.sink.physically_closed
    assert op.controller.storage.physically_closed


def test_transient_device_notification_and_actual_output_change_latch_failure(qapp, trial):
    class Output(QObject):
        deviceChanged = Signal()
        def device(self): return self
        def id(self): return b"\x01"
    session = trial()
    binding = gui._DeviceBinding(session, lambda: ("01", ["01"]))
    output = Output()
    binding.register_output(output)
    assert binding.check()
    output.deviceChanged.emit()  # restored identity still cannot undo notification
    assert not binding.check() and session.failure == "s27_output_device_changed"
    output.deleteLater()
    qapp.sendPostedEvents(None, 0)


@pytest.mark.parametrize("failure", [False, True])
def test_delayed_source_release_and_failure_preserve_db_owner(qapp, trial, failure):
    class Delayed(HeldPlayer):
        def play(self, path, *, playback_id, start_authorized):
            accepted = super().play(path, playback_id=playback_id, start_authorized=start_authorized)
            self.events.append(("terminal", playback_id, "completed"))
            if failure:
                self.events.append(("release_failed", playback_id, ""))
            return accepted
        @property
        def cleanup_unconfirmed(self): return failure and self.id is not None and not self.release
    player = Delayed()
    observed = []
    def action(op, stage):
        if player.id and op.sink.sequence and not player.release:
            assert not op.controller.storage.physically_closed
            assert not op.controller.completed_before_close
            assert not op.sink.receipts
            observed.append(True)
            player.release = True
        return False
    result, op, _ = drive(qapp, trial(), player=player, action=action)
    assert observed and op.controller.storage.physically_closed
    assert result["state"] == ("UNKNOWN" if failure else "PASS")


def test_late_foreign_playback_events_cannot_establish_receipt(qapp, trial):
    class Late(gui.RecordingPlayer):
        def play(self, path, *, playback_id, start_authorized):
            self.events.extend((("started", "old-id", ""),
                ("terminal", "old-id", "completed"), ("released", "old-id", "")))
            return super().play(path, playback_id=playback_id, start_authorized=start_authorized)
    result, _, _ = drive(qapp, trial(), player=Late())
    assert result["state"] == "PASS" and result["sink_receipts"] == 1
    assert all(e["playback_id"] != "old-id" for e in result["playback_events"])


def test_early_unknown_snapshot_keeps_final_started_observation_in_closure(qapp, trial):
    holder = []
    class StartedThenFailed(gui.RecordingPlayer):
        def play(self, path, *, playback_id, start_authorized):
            accepted = super().play(path, playback_id=playback_id, start_authorized=start_authorized)
            op = holder[0]
            # Backend has already emitted matching started into its queue, but
            # the trial observer has not polled it when a failure fixes UNKNOWN.
            op.fail("s27_injected_failure")
            return accepted
    def action(op, stage):
        if not holder: holder.append(op)
        return False
    result, _, _ = drive(qapp, trial(), player=StartedThenFailed(), action=action)
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["simulated_playback_started"] == 0
    assert result["closure"]["simulated_playback_started"] == 1
    assert result["real_playback"] == result["closure"]["real_playback"] == 0
    assert any(e["kind"] == "started" for e in result["closure"]["playback_events"])


@pytest.mark.parametrize("expire", [False, True])
def test_normal_gui_close_notification_waits_on_same_native_owner(qapp, trial, expire):
    clock = [0.]
    session = trial(lambda: clock[0])
    entered, release = Event(), Event()
    peers = []
    observations = []
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close = peer.close
        def held():
            entered.set()
            assert release.wait(4)
            return close()
        peer.close = held
        peers.append(peer)
        return peer
    def action(op, stage):
        c = op.controller
        if stage[0] == 4 and entered.is_set():
            if not c.closing:
                op.window.close_button.click()
                c._close_started = monotonic() - 3
            wait = Path(session.plan.root) / "evidence/close-wait.json"
            if wait.exists() and not observations:
                assert not (wait.parent / "result.json").exists()
                assert not c.storage.physically_closed and not peers[0].returned
                observations.append(json.loads(wait.read_text()))
                if expire: clock[0] = 601.
                release.set()
        return False
    try:
        result, op, _ = drive(qapp, session, peer_factory=factory, action=action)
    finally:
        release.set()
    assert observations and observations[0]["observation"] == "WAITING"
    assert result["state"] == ("UNKNOWN" if expire else "PASS")
    assert result["close_wait_observed"] and op.controller.storage.physically_closed
    assert len(peers) == 1 and peers[0].returned


def test_storage_unknown_keeps_same_db_and_never_regenerates(qapp, trial, monkeypatch):
    from app.normal.storage import NormalStore
    from app.s1.model import WriteResult
    original = NormalStore.write
    injected = []
    def uncertain(store, command, *args):
        result = original(store, command, *args)
        if command.__class__.__name__ == "TerminalWrite" and not injected:
            injected.append(True)
            return WriteResult("pending", "synthetic_unconfirmed")
        return result
    monkeypatch.setattr(NormalStore, "write", uncertain)
    observed = []
    def action(op, stage):
        c = op.controller
        if op.session.failure and c.active and c.active.result and c._pending is None and not observed:
            assert not c.storage.physically_closed
            assert c.active.completed_text == c.plan.assistant
            observed.append(True)
            c.retry()  # same DB reconcile, never a new LLM/Native request
        return False
    result, op, _ = drive(qapp, trial(), action=action)
    assert observed and result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["failure"] == "s11_owner_unconfirmed"
    assert result["closure"]["counts"]["generate"] == 1
    assert rows(op.session) == [("SUCCEEDED", op.plan.user, op.plan.assistant)]


@pytest.mark.parametrize("where", ["construct", "show"])
def test_window_failure_closes_same_controller_storage_owner(qapp, trial, monkeypatch, where):
    original = gui._GuiWindow
    class Failed(original):
        def __init__(self, *args, **kwargs):
            if where == "construct": raise RuntimeError("synthetic window constructor failure")
            super().__init__(*args, **kwargs)
        def show(self):
            raise RuntimeError("synthetic window show failure")
    monkeypatch.setattr(gui, "_GuiWindow", Failed)
    result, op, _ = drive(qapp, trial())
    assert result["state"] == "UNKNOWN" and result["failure"] == "s27_gui_presentation_failed"
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["closure"]["counts"].get("worker", 0) == 0


def test_new_plan_and_proof_are_distinct_and_old_approval_never_activates_gui(trial):
    plan = trial().plan
    again = gui_gate.GuiPlaybackPlan.from_record(plan.record())
    assert again.fingerprint == plan.fingerprint
    assert plan.record()["limits"]["real_playback"] == 1
    assert plan.tts.record()["limits"]["real_playback"] == 0
    with pytest.raises(TtsWorkerError): gate.TrialPlan.from_record(plan.record())
    with pytest.raises(TtsWorkerError): gate.validate_approval(plan, approval(plan))
    with pytest.raises(TtsWorkerError): gui_gate.GuiPlaybackPlan.from_record(plan.tts.record())
    for changed in ({"gain": 0.1}, {"gain": 0}, {"device_id_hex": ""}, {"device_id_hex": "zz"}):
        with pytest.raises(TtsWorkerError): replace(plan, **changed)


@pytest.mark.parametrize("changes", [dict(real_playback_approved=False), dict(output_device_confirmed=False),
    dict(real_playback_approved=1), dict(approved_on=date(2020, 1, 1)), dict(plan_sha256="b" * 64)])
def test_gui_approval_requires_new_exact_plan_device_and_playback(tmp_path, changes):
    root = tmp_path / "unused"
    launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(root / "runtime"))
    plan = gui_gate.GuiPlaybackPlan(gate.TrialPlan(launch, str(root), (),
        dict(name="fake", uuid="fake", pci_bus_id="fake")), "01")
    with pytest.raises(TtsWorkerError):
        gui_gate.validate_gui_approval(plan, approval(plan, **changes), state_reader=lambda: ("a" * 40, True))
    assert not root.exists()


def test_new_child_proof_binds_same_plan_authority_and_single_start(trial, monkeypatch):
    session = trial(clock=lambda: 1.)
    plan = session.plan
    proof = dict(schema=plan.proof_schema, plan=plan.record(), approval=approval(plan).record(),
                 deadline=600., nonce="a" * 32)
    evidence = Path(plan.root) / "evidence"
    # This is synthetic proof data, never an activated live parent/session.
    (evidence / "start.json").write_bytes(canonical(dict(plan=plan.fingerprint, live=True, deadline=600.)))
    gate.write_once(evidence / "authority.json", proof)
    monkeypatch.setattr(gui_gate.GuiPlaybackPlan, "verify_pins", lambda self: None)
    child = child_session(io.BytesIO(canonical(proof) + b"\n"), clock=lambda: 1.)
    assert child.plan.fingerprint == plan.fingerprint and child.deadline == 600.
    with pytest.raises(FileExistsError):
        child_session(io.BytesIO(canonical(proof) + b"\n"), clock=lambda: 1.)
    altered = dict(proof, plan=replace(plan, device_id_hex="02").record())
    with pytest.raises(TtsWorkerError):
        child_session(io.BytesIO(canonical(altered) + b"\n"), clock=lambda: 1.)


def test_fake_only_cli_cannot_accept_live_plan_device_or_without_fake(monkeypatch):
    monkeypatch.setattr(gui, "run_fake_gui", lambda root: dict(state="PASS"))
    assert gui.main(["--fake", "--root", "C:/synthetic-unused"]) == 0
    for args in (["--root", "C:/synthetic-unused"],
                 ["--fake", "--root", "C:/synthetic-unused", "--live"],
                 ["--fake", "--root", "C:/synthetic-unused", "--device", "01"]):
        with pytest.raises(SystemExit): gui.main(args)


def test_physical_adapter_lazily_selects_exact_output_without_constructing_real_audio(qapp, trial, monkeypatch):
    from PySide6 import QtMultimedia
    class Device:
        def __init__(self, value): self.value = value
        def id(self): return self.value
    wanted, other = Device(b"\x01"), Device(b"\x02")
    allocated, admission = [], []
    class Output(QObject):
        deviceChanged = Signal()
        def __init__(self, device, parent):
            super().__init__(parent)
            self.chosen = device
            allocated.append(self)
        def device(self): return self.chosen
    class Devices:
        @staticmethod
        def audioOutputs(): return [other, wanted]
    class Lazy:
        def __init__(self, *, parent, output_factory): self.factory = output_factory
    monkeypatch.setattr(QtMultimedia, "QAudioOutput", Output)
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", Devices)
    monkeypatch.setattr(gui, "_QtPlayer", Lazy)
    monkeypatch.setattr(gui, "require_live", lambda session: admission.append(session))
    session = trial()
    binding = gui._DeviceBinding(session, lambda: ("01", ["01", "02"]))
    adapter = physical_builder(session, binding, parent=qapp)
    assert not allocated and not admission
    output = adapter.factory()
    assert output.chosen is wanted and output.parent() is qapp
    assert admission == [session] and len(binding.outputs) == 1
    output.deviceChanged.emit()
    assert session.failure == "s27_output_device_changed"
    binding.retire_outputs()


def test_audio_cleanup_recheck_is_shared_by_gui_and_operator(qapp, trial, monkeypatch):
    from app.normal.controller import NormalController
    calls = []
    monkeypatch.setattr(NormalController, "can_retry_audio_cleanup", property(lambda self: True))
    monkeypatch.setattr(NormalController, "retry_audio_cleanup", lambda self: calls.append(self.audio))
    result, op, _ = drive(qapp, trial())
    c = op.controller
    assert c.can_retry_audio_cleanup
    c.retry_audio_cleanup()
    assert not c.can_retry_audio_cleanup
    assert c.retry_audio_cleanup() is False and len(calls) == 1
    assert calls[0] is c.audio and result["state"] == "PASS"


def test_fake_gui_preview_uses_normal_window_and_fixed_controls(qapp, trial):
    captured = []
    def action(op, stage):
        if stage[0] == 2 and op.controller.audio_ready and not captured:
            path = Path("outputs/s27-gui-fake-preview.png").absolute()
            assert op.window.grab().save(str(path))
            captured.append(path)
        return False
    result, _, _ = drive(qapp, trial(), action=action)
    assert result["state"] == "PASS" and captured
