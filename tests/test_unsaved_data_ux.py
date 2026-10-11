"""B1/R3製品操作の隔離E2E。実Qt loop/SQLite、合成本文/fake providerのみ。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", [
    "draft_close", "normal", "pending_terminal", "failed_terminal",
    "unknown_initial", "unknown_terminal", "retry_initial", "retry_terminal",
    "retry_exhausted", "late_close", "held_draft", "navigation",
    "observation_failure", "idle_close",
])
def test_unsaved_product_operations_in_real_event_loop(tmp_path, mode):
    result = subprocess.run([
        sys.executable, str(Path(__file__).with_name("unsaved_data_ux_probe.py")),
        mode, str(tmp_path / "case"),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["checked"] and not out.get("watchdog"), out
    assert out["gui_ticks"] >= 2, out
    if mode in ("normal", "pending_terminal", "retry_initial", "retry_terminal"):
        assert out["qt_disposed"] and out["storage_closed"] and out["quit_count"] == 1, out
        assert out["destroyed_on_owner_thread"], out
    else:
        assert out["quit_count"] == 0 and out["body_retained"], out


def test_core_recovery_projection_preserves_recipient_exit_obligation():
    from test_turn_persistence import FakeStore, prepare
    from app.models.conversation_create import AttemptDurability
    from app.services.turn_persistence import NonMaterializedDataOwner, TurnPersistenceOwner

    core = TurnPersistenceOwner(FakeStore(initial=[(AttemptDurability.NOT_COMMITTED, None)]))
    ticket, _request = prepare(core, text="synthetic retained recipient body")
    core.advance()
    core.stop_saving(ticket)
    recipient = NonMaterializedDataOwner()
    assert core.resolve_not_materialized(ticket, recipient)
    before = core.observe()
    assert core.inspect(ticket).retired and before.pending_private_retention == 1
    body, = core.retained_bodies()
    assert body.user_text == "synthetic retained recipient body" and body.save_failed
    assert core.observe() == before and core.retained_bodies() == (body,)


def test_input_recovery_projection_covers_handoff_before_and_after_return_loss(qapp, monkeypatch):
    from test_input_admission import environment, send, advance
    env = environment()
    accepted = send(env, "synthetic handoff body").accepted
    before = env.input.observe()
    assert env.input.protected_inputs() == (accepted.intent,)
    assert env.input.observe() == before
    env.input.selection_changed()
    assert env.input.protected_inputs() == (accepted.intent,)  # no held slot, no recipient yet
    accept = env.input.unsaved_owner.accept
    def lost(data):
        accept(data)
        raise RuntimeError("synthetic recipient return loss")
    monkeypatch.setattr(env.input.unsaved_owner, "accept", lost)
    advance(env)
    assert env.input.protected_inputs() == (accepted.intent,)  # exact-intent dedup of both custodians
    assert env.input.unsaved_owner.retained()[0].accepted is accepted
