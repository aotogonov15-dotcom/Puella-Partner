"""Async admission queue custody with real MainWindow/Qt and synthetic SQLite."""
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from shiboken6 import isValid

from app.services.input_admission import InputDisposition, InputReason
from test_persistent_startup import startup_product, create_main, rows, wait_for


def ready_product(startup_product):
    ui = startup_product()
    cid = create_main(ui)
    wait_for(lambda: ui.p.emergency.settled)
    return ui, cid


def assert_no_admission_job(emergency):
    assert emergency._admission_lease is None
    assert not any(kind == "admit" for kind, _, _ in emergency._jobs)
    assert emergency._notification is None


def assert_saved_once(ui, cid, text):
    wait_for(lambda: len(ui.provider.calls) == 1 and rows(ui)
        and rows(ui)[0][1] == "SUCCEEDED" and ui.p.emergency.settled
        and not ui.p.core.observe().unresolved_logical_tickets
        and not ui.p.adapter.observe_shutdown().progress_pending)
    assert len(ui.provider.calls) == 1
    assert rows(ui) == [(cid.value, "SUCCEEDED", text, ui.provider.result.reply)]
    assert not ui.p.editor._pending
    assert_no_admission_job(ui.p.emergency)


def normal_close(ui):
    natives = (ui.window, ui.s, ui.store._thread, ui.root, ui.tts, ui.player)
    destroyed = []
    for native in natives:
        native.destroyed.connect(lambda: destroyed.append(get_ident()))
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.quit_calls == [True] and ui.root.qt_disposed
    assert ui.store.observe().physically_closed and ui.s.settings_worker.physically_closed
    assert all(not isValid(native) for native in natives)
    assert set(destroyed) == {get_ident()}


@pytest.mark.parametrize("finish", ["retry", "close"])
@pytest.mark.parametrize("reject_return_loss", [False, True])
def test_full_queue_rejects_exact_input_without_orphan_and_allows_retry_or_close(
        startup_product, monkeypatch, finish, reject_return_loss):
    ui, cid = ready_product(startup_product)
    emergency = ui.p.emergency
    emergency.show_recovery()
    entered, release = Event(), Event()
    import app.services.emergency_backup as backup
    original_export = backup.export_body
    def hold_export(*args):
        entered.set()
        assert release.wait(10)
        return original_export(*args)
    monkeypatch.setattr(backup, "export_body", hold_export)
    enqueue = emergency._enqueue
    if reject_return_loss:
        def lost_rejection(kind, data, callback):
            result = enqueue(kind, data, callback)
            if kind == "admit":
                assert result is False
                raise RuntimeError("synthetic rejection return loss")
            return result
        monkeypatch.setattr(emergency, "_enqueue", lost_rejection)
    assert emergency.export(ui.directory / "synthetic-export.txt", SimpleNamespace(text="synthetic export"))
    emergency.advance()
    wait_for(entered.is_set)
    try:
        assert emergency.prune_button.isEnabled()
        for _ in range(8): emergency.prune_button.click()
        assert len(emergency._jobs) == 8
        text = "  synthetic queue pressure input  "
        ui.window.message_input.setText(text)
        revision = ui.p.editor.current_revision
        selection = ui.p.binding.selection
        activation = ui.window.chat_activation
        assert ui.window.send_button.isEnabled()
        ui.window.send_button.click()
        intent = ui.p.editor._intent
        receipt = intent.receipt
        assert receipt is not None
        assert receipt.disposition is InputDisposition.REJECTED and receipt.reason is InputReason.NOT_READY
        assert intent.submission.user_text == text and intent.submission.input_revision == revision
        assert intent.selection is selection and intent.activation is activation
        assert ui.window.message_input.text() == text and ui.p.editor.current_revision == revision
        assert not ui.p.editor._pending and not ui.provider.calls and rows(ui) == []
        assert_no_admission_job(emergency)
        # Duplicate publication of the rejected intent reuses its exact receipt.
        assert ui.p.admission.submit(intent) is receipt
        ui.window.send_button.click()
        second = ui.p.editor._intent
        assert second is not intent and second.receipt.disposition is InputDisposition.REJECTED
        assert second.submission is intent.submission and second.selection is selection
        assert_no_admission_job(emergency)
        assert not emergency.settled and emergency._worker.is_alive()
        if finish == "close":
            ui.window.message_input.clear()  # explicit user resolution before close
            ui.close.request_close()
            ui.close.request_close()
            assert not ui.quit_calls and not emergency.settled
    finally:
        release.set()
    if finish == "close":
        wait_for(lambda: bool(ui.quit_calls))
        assert ui.quit_calls == [True] and ui.root.qt_disposed
        assert ui.store.observe().physically_closed and ui.s.settings_worker.physically_closed
        assert emergency._admission_lease is None and not ui.p.editor._pending
        assert not ui.provider.calls and rows(ui) == []
    else:
        monkeypatch.setattr(emergency, "_enqueue", enqueue)
        wait_for(lambda: emergency.settled)
        assert emergency.rescan()
        wait_for(lambda: emergency.settled and emergency.recovery_ready)
        ui.window.send_button.click()
        retry = ui.p.editor._intent
        assert retry is not second and retry.submission is intent.submission and retry.selection is selection
        assert_saved_once(ui, cid, text)
        normal_close(ui)


@pytest.mark.parametrize("loss", ["after_enqueue", "false_after_enqueue", "before_registration",
                                  "append_before_registration", "synchronous_receipt"])
def test_enqueue_reconciliation_uses_actual_job_and_canonical_receipt(startup_product, monkeypatch, loss):
    ui, cid = ready_product(startup_product)
    emergency = ui.p.emergency
    enqueue = emergency._enqueue
    registered, completed = [], []
    class AppendThenFail(list):
        def append(self, job):
            super().append(job)
            if job[0] == "admit": raise RuntimeError("synthetic append return loss")
    if loss == "append_before_registration":
        emergency._jobs = AppendThenFail(emergency._jobs)
    def injected(kind, data, callback):
        if kind != "admit": return enqueue(kind, data, callback)
        registered.append(data)
        if loss == "before_registration": raise RuntimeError("synthetic pre-publication failure")
        def observed(*args):
            completed.append(data)
            return callback(*args)
        result = enqueue(kind, data, observed)
        if loss == "synchronous_receipt":
            emergency.advance()
            wait_for(lambda: data["ready"].is_set())
            emergency.advance()
            assert data["intent"].receipt is not None and data["done"].is_set()
            # Outer Input.submit must return this canonical receipt on reentry.
            return False
        if loss == "false_after_enqueue": return False
        raise RuntimeError("synthetic accepted enqueue return loss")
    monkeypatch.setattr(emergency, "_enqueue", injected)
    submit, receipts = ui.p.admission.submit, []
    def observed_submit(*args, **kwargs):
        receipt = submit(*args, **kwargs)
        receipts.append(receipt)
        return receipt
    monkeypatch.setattr(ui.p.admission, "submit", observed_submit)
    text = "synthetic enqueue identity"
    ui.window.message_input.setText(text)
    ui.window.send_button.click()
    assert len(registered) == 1
    intent = registered[0]["intent"]
    if loss == "synchronous_receipt": assert receipts[-1] is intent.receipt
    else: assert ui.p.editor._intent is intent
    if loss == "before_registration":
        assert intent.receipt.disposition is InputDisposition.REJECTED
        assert registered[0]["done"].is_set() and not registered[0]["queued"]
        assert_no_admission_job(emergency)
        assert not completed and not ui.provider.calls and rows(ui) == []
        assert ui.window.message_input.text() == text
        monkeypatch.setattr(emergency, "_enqueue", enqueue)
        ui.window.send_button.click()
    else:
        # Repeated clicks reuse the pending intent; accepted publication is one-shot.
        ui.window.send_button.click()
    assert_saved_once(ui, cid, text)
    if loss != "before_registration":
        assert intent.receipt.disposition is InputDisposition.ACCEPTED
        assert ui.p.admission.submit(intent) is intent.receipt
        assert completed == [registered[0]] and registered[0]["done"].is_set()
    normal_close(ui)


def test_unknown_input_publication_keeps_exact_worker_until_receipt_then_retries_notification(
        startup_product, monkeypatch):
    ui, cid = ready_product(startup_product)
    emergency = ui.p.emergency
    allow, attempted = Event(), Event()
    submit = ui.p.admission.submit
    def unavailable(*args, **kwargs):
        lease = emergency._admission_lease
        if lease is not None and lease["ready"].is_set() and not allow.is_set():
            attempted.set()
            raise RuntimeError("synthetic Input publication unavailable")
        return submit(*args, **kwargs)
    monkeypatch.setattr(ui.p.admission, "submit", unavailable)
    enqueue = emergency._enqueue
    leases, notifications = [], []
    def delayed_notification(kind, data, callback):
        if kind != "admit": return enqueue(kind, data, callback)
        leases.append(data)
        def returned(*args):
            notifications.append(data)
            result = callback(*args)
            if len(notifications) == 1: raise RuntimeError("synthetic callback return loss")
            return result
        return enqueue(kind, data, returned)
    monkeypatch.setattr(emergency, "_enqueue", delayed_notification)
    text = "synthetic unknown receipt"
    ui.window.message_input.setText(text)
    ui.window.send_button.click()
    intent = ui.p.editor._intent
    try:
        wait_for(attempted.is_set)
        lease, = leases
        worker = emergency._worker
        assert intent.receipt is None and lease["ready"].is_set() and not lease["done"].is_set()
        assert worker.is_alive() and not emergency.settled
        assert not ui.provider.calls and rows(ui) == [] and ui.window.message_input.text() == text
        ui.window.send_button.click()
        assert leases == [lease] and emergency._worker is worker and intent.receipt is None
    finally:
        allow.set()
    assert_saved_once(ui, cid, text)
    assert lease["done"].is_set() and notifications == [lease, lease]
    assert intent.receipt.disposition is InputDisposition.ACCEPTED
    normal_close(ui)


def test_enqueued_admission_close_race_rejects_and_waits_for_physical_return(startup_product, monkeypatch):
    ui, _ = ready_product(startup_product)
    emergency = ui.p.emergency
    entered, release = Event(), Event()
    import app.services.recovery_workflow as workflow
    certificate = workflow.inventory_certificate
    def hold(*args):
        result = certificate(*args)
        if emergency._admission_lease is not None:
            entered.set()
            assert release.wait(10)
        return result
    monkeypatch.setattr(workflow, "inventory_certificate", hold)
    ui.window.message_input.setText("synthetic close race")
    ui.window.send_button.click()
    intent = ui.p.editor._intent
    wait_for(entered.is_set)
    worker = emergency._worker
    lease = emergency._admission_lease
    try:
        ui.window.message_input.clear()
        ui.close.request_close()
        ui.close.request_close()
        assert not ui.quit_calls and worker.is_alive() and not emergency.settled
        assert intent.receipt is None and not lease["done"].is_set()
    finally:
        release.set()
    wait_for(lambda: bool(ui.quit_calls))
    assert intent.receipt.disposition is InputDisposition.REJECTED and intent.receipt.reason is InputReason.CLOSED
    assert lease["done"].is_set() and not worker.is_alive() and emergency._admission_lease is None
    assert not ui.provider.calls and rows(ui) == [] and not ui.p.editor._pending
    assert ui.quit_calls == [True] and ui.root.qt_disposed
    assert ui.store.observe().physically_closed and ui.s.settings_worker.physically_closed


def test_late_completion_of_previous_lease_cannot_release_new_input(startup_product, monkeypatch):
    ui, cid = ready_product(startup_product)
    emergency = ui.p.emergency
    enqueue = emergency._enqueue
    notification, allow = Event(), Event()
    jobs = []
    def observed(kind, data, callback):
        if kind != "admit": return enqueue(kind, data, callback)
        jobs.append((data, callback))
        first = len(jobs) == 1
        def returned(*args):
            result = callback(*args)
            if first and not allow.is_set():
                notification.set()
                raise RuntimeError("synthetic delayed completion acknowledgement")
            return result
        return enqueue(kind, data, returned)
    monkeypatch.setattr(emergency, "_enqueue", observed)
    ui.window.message_input.setText("synthetic first explicit send")
    ui.window.send_button.click()
    try:
        wait_for(lambda: notification.is_set() and rows(ui) and rows(ui)[0][1] == "SUCCEEDED"
            and not ui.p.adapter.observe_shutdown().progress_pending
            and not ui.p.core.observe().unresolved_logical_tickets)
        first, complete = jobs[0]
        assert first["done"].is_set() and emergency._admission_lease is None
        assert emergency._notification is not None and not emergency.settled
        ui.window.message_input.setText("synthetic second explicit send")
        ui.window.send_button.click()
        second, = [data for data, _ in jobs[1:]]
        assert emergency._admission_lease is second and second["intent"].receipt is None
        complete(True, True)  # duplicate late callback for the physically returned job
        complete(True, True)
        assert emergency._admission_lease is second and not second["done"].is_set()
    finally:
        allow.set()
    wait_for(lambda: len(rows(ui)) == 2 and all(row[1] == "SUCCEEDED" for row in rows(ui))
        and emergency.settled and not ui.p.adapter.observe_shutdown().progress_pending
        and not ui.p.core.observe().unresolved_logical_tickets)
    assert len(ui.provider.calls) == 2 and len(jobs) == 2
    assert [row[:3] for row in rows(ui)] == [(cid.value, "SUCCEEDED", "synthetic first explicit send"),
                                          (cid.value, "SUCCEEDED", "synthetic second explicit send")]
    assert first["intent"].receipt.accepted is not second["intent"].receipt.accepted
    assert not ui.p.editor._pending
    assert_no_admission_job(emergency)
    normal_close(ui)


def test_cancel_and_reentrant_close_keep_accepted_worker_until_actual_return(startup_product, monkeypatch):
    ui, cid = ready_product(startup_product)
    entered, release = Event(), Event()
    def provider_wait():
        entered.set()
        assert release.wait(10)
    ui.provider.hook = provider_wait
    ui.window.message_input.setText("synthetic cancelled input")
    ui.window.send_button.click()
    intent = ui.p.editor._intent
    try:
        wait_for(entered.is_set)
        assert intent.receipt.disposition is InputDisposition.ACCEPTED
        ui.p.admission.cancel(intent.receipt.accepted)
        ui.p.admission.cancel(intent.receipt.accepted)
        ui.close.request_close()
        ui.close.request_close()
        assert not ui.quit_calls and ui.p.adapter.observe_shutdown().progress_pending
        assert len(ui.provider.calls) == 1 and rows(ui)[0][1] == "PENDING"
    finally:
        release.set()
    wait_for(lambda: bool(ui.quit_calls))
    assert len(ui.provider.calls) == 1 and len(rows(ui)) == 1
    assert rows(ui)[0][:3] == (cid.value, "CANCELLED", "synthetic cancelled input")
    assert ui.p.emergency._admission_lease is None and not ui.p.editor._pending
    assert ui.quit_calls == [True] and ui.root.qt_disposed
    assert ui.store.observe().physically_closed and ui.s.settings_worker.physically_closed


@pytest.mark.parametrize("fault", ["constructor", "start_return", "result_publication"])
def test_worker_launch_and_result_loss_keep_exact_admission_job(startup_product, monkeypatch, fault):
    ui, cid = ready_product(startup_product)
    emergency = ui.p.emergency
    import app.services.emergency_backup as backup
    thread = backup.Thread
    jobs, workers = [], []
    enqueue = emergency._enqueue
    def registered(kind, data, callback):
        if kind == "admit": jobs.append(data)
        return enqueue(kind, data, callback)
    monkeypatch.setattr(emergency, "_enqueue", registered)
    def factory(*, target, **kwargs):
        values = dict(zip(target.__code__.co_freevars, (c.cell_contents for c in target.__closure__)))
        if values["kind"] != "admit": return thread(target=target, **kwargs)
        if fault == "constructor": raise RuntimeError("synthetic Thread construction failure")
        def run():
            target()
            if fault == "result_publication": emergency._result = None
        worker = thread(target=run, **kwargs)
        workers.append(worker)
        if fault == "start_return":
            start = worker.start
            def lost_start():
                start()
                raise RuntimeError("synthetic accepted Thread start return loss")
            worker.start = lost_start
        return worker
    monkeypatch.setattr(backup, "Thread", factory)
    text = "synthetic worker receipt"
    ui.window.message_input.setText(text)
    ui.window.send_button.click()
    intent = ui.p.editor._intent
    wait_for(lambda: intent.receipt is not None and emergency.settled)
    lease, = jobs
    assert lease["done"].is_set() and emergency._worker_job is None
    assert not ui.p.editor._pending
    if fault == "constructor":
        assert intent.receipt.disposition is InputDisposition.REJECTED
        assert not workers and not ui.provider.calls and rows(ui) == []
        assert ui.window.message_input.text() == text
        monkeypatch.setattr(backup, "Thread", thread)
        ui.window.send_button.click()
    else:
        assert intent.receipt.disposition is InputDisposition.ACCEPTED
        assert len(workers) == 1 and not workers[0].is_alive()
    assert_saved_once(ui, cid, text)
    normal_close(ui)


def test_unknown_start_retains_exact_job_until_late_physical_evidence(startup_product, monkeypatch):
    ui, _ = ready_product(startup_product)
    emergency = ui.p.emergency
    import app.services.emergency_backup as backup
    thread = backup.Thread
    launches = []
    def factory(*, target, **kwargs):
        worker = thread(target=target, **kwargs)
        values = dict(zip(target.__code__.co_freevars, (c.cell_contents for c in target.__closure__)))
        if values["kind"] == "admit":
            launches.append((worker, worker.start))
            def uncertain_start(): raise RuntimeError("synthetic unknown start return")
            worker.start = uncertain_start
        return worker
    monkeypatch.setattr(backup, "Thread", factory)
    ui.window.message_input.setText("synthetic unknown launch")
    ui.window.send_button.click()
    intent = ui.p.editor._intent
    wait_for(lambda: emergency._launch_uncertain)
    lease = emergency._admission_lease
    worker, late_start = launches[0]
    try:
        assert emergency._worker_job[0] == "admit" and emergency._worker_job[1] is lease
        assert lease["queued"] and not lease["ready"].is_set() and not lease["done"].is_set()
        assert intent.receipt is None and not emergency.settled
        ui.window.send_button.click()
        assert len(launches) == 1 and emergency._worker is worker and intent.receipt is None
        ui.window.message_input.clear()
        ui.close.request_close()
        assert not ui.quit_calls and not ui.provider.calls and rows(ui) == []
    finally:
        late_start()  # fault executor supplies late acceptance for the SAME reserved Thread
    wait_for(lambda: bool(ui.quit_calls))
    assert intent.receipt.disposition is InputDisposition.REJECTED and intent.receipt.reason is InputReason.CLOSED
    assert len(launches) == 1 and not worker.is_alive() and lease["done"].is_set()
    assert emergency._worker_job is None and emergency._admission_lease is None
    assert not ui.provider.calls and rows(ui) == [] and not ui.p.editor._pending
    assert ui.quit_calls == [True] and ui.root.qt_disposed and ui.store.observe().physically_closed
