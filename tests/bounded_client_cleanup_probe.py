"""Separate-PID real Qt/Store/adapter cleanup faults, fixed HTTP Mock only."""

import json
import os
from pathlib import Path
import sys
import sqlite3
from threading import Event

import httpx

import app.smoke.trial as trial
from app.smoke.live_execution import ExecutionGate, ExecutionIssuer, ProductExecutionObserver
from test_bounded_live_admission import contract
from test_bounded_live_execution import ExecutionSdkProbe
from test_bounded_responses_transport import sse


def run(mode, root, trial_id):
    from scripts.isolated_smoke import configure_environment
    paths = trial.TrialPaths(root, trial_id=trial_id, model="gpt-5-mini", max_output_tokens=4096).reopen()
    configure_environment(paths)
    import openai
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    entered, proceed = Event(), Event()
    holders, originals, calls = [], [], []
    original_sdk = openai.OpenAI

    def construct(**options):
        http = options["http_client"]
        originals.append((http, http.close))

        def broken_close():
            calls.append(True)
            entered.set()
            assert proceed.wait(5)
            raise RuntimeError("synthetic client cleanup failure")

        http.close = broken_close
        if mode == "constructor":
            raise RuntimeError("synthetic constructor failure")
        return original_sdk(**options)

    openai.OpenAI = construct

    def factory(paths):
        provider = ExecutionSdkProbe(paths, lambda _: httpx.Response(200,
            headers={"content-type": "text/event-stream"}, content=sse()), issue=False)
        holders.append(provider)
        return provider

    trial.BoundedTrialService = factory
    app = QApplication([])
    window, coordinator, sessions, orchestrator = trial.compose_trial(app, paths)
    provider = holders[0]
    product = window.persistence_product
    startup = window.persistent_startup
    provider.conditions = contract(provider.transport_binding, window.character_profiles[0].build_instructions())
    provider._admission_contract = provider.conditions
    grant = ExecutionIssuer(provider.budget).issue_offline(provider.conditions)
    provider._execution_gate = ExecutionGate(grant, provider.budget, clock=provider.admission_clock)
    provider._observe = ProductExecutionObserver(product.adapter)
    stage, execution, state, winner = "startup", None, None, None

    def tick():
        nonlocal stage, execution, state, winner
        try:
            if startup.page == "title":
                startup.title_screen.enter.click()
            if stage == "startup" and startup._routed and startup.settings is not None and not startup._jobs:
                startup.select_character(window.character_profiles[0], text_only=True)
                stage = "select"
            elif stage == "select" and startup.page == "create_main":
                startup.create_main()
                stage = "ready"
            elif stage in {"select", "ready"} and startup.sending_ready:
                window.message_input.setText("synthetic cleanup fault")
                window.send_current_message()
                stage = "entered"
            elif stage == "entered" and entered.is_set():
                state = next(iter(provider._pending_attempts.values()))
                execution = next(e for e in product.adapter._executions.values() if not e.retired)
                assert not state["lease"].released
                if mode == "stop":
                    assert window.request_chat_stop()
                elif mode == "appclose":
                    coordinator.request_close()
                proceed.set()
                stage = "terminal"
            elif stage == "terminal" and execution.retired:
                decision = product.core.inspect(execution.ticket).semantic
                winner = decision
                expected = {"normal": "SUCCEEDED", "constructor": "FAILED", "stop": "CANCELLED",
                            "appclose": "INTERRUPTED"}[mode]
                assert decision.state.value == expected, (mode, decision.state.value)
                assert not product.core.observe().unresolved_logical_tickets
                with sqlite3.connect((paths.app / "conversations/conversations.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
                    assert db.execute("SELECT status, user_text, assistant_text FROM turns").fetchall() == [
                        (expected, "synthetic cleanup fault", "canonical final" if mode == "normal" else None)]
                assert product.adapter.observe_shutdown().pending_cleanup == 1
                assert len(provider.budget.inspect_trial()) == 1 and len(calls) == 1
                assert next(iter(provider._pending_attempts.values())) is state
                assert not state["lease"].released and not provider.accepts_new_requests
                draft = "  synthetic retained draft\u00a0 "
                window.message_input.setText(draft)
                window.send_current_message()
                assert window.message_input.text() == draft
                window.message_input.clear()  # probe withdraws its synthetic draft
                coordinator.request_close()
                stage = "blocked"
            elif stage == "blocked":
                observation = coordinator._persistence.observe()
                assert not observation.drained and not observation.settled
                assert "persistence.execution" in observation.blockers
                assert not window.product_composition.qt_disposed
                assert not window.conversation_binding.store.observe().physically_closed
                # A late external test cleanup is not a successful product
                # close receipt and cannot replace the winner or free the lease.
                for http, real_close in originals:
                    http.close = real_close
                    real_close()
                assert provider.observe_client_cleanup()[0] == 1 and not state["lease"].released
                assert decision_for(execution) is winner
                facts = dict(pid=os.getpid(), mode=mode, terminal=decision_for(execution).state.value,
                    attempt_retained=True, lease_retained=True, pending_cleanup=1,
                    registry_retired=execution.retired, draft_preserved=True, spent=1,
                    appclose_blocked=True, worker_returned=execution.physical_returned)
                (paths.logs / f"cleanup-{mode}.json").write_text(json.dumps(facts))
                print(json.dumps(facts), flush=True)
                # The product correctly cannot quit. End only this fault probe
                # process after recording its unresolved, physically returned
                # worker; never claim normal AppClose or drop product duties.
                os._exit(0)
        except BaseException:
            import traceback
            traceback.print_exc()
            os._exit(94)

    def decision_for(execution):
        return product.core.inspect(execution.ticket).semantic

    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()

    def timeout():
        print(json.dumps(dict(mode=mode, stage=stage)), flush=True)
        os._exit(93)

    QTimer.singleShot(30000, app, timeout)
    window.show()
    app.exec()
    raise AssertionError("cleanup fault must not permit normal application quit")


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
