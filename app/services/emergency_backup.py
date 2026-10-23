"""GUI snapshot projection and one serial file worker, separate from DB owners."""

from dataclasses import fields
from enum import Enum
from functools import wraps
import json
from threading import Condition, Event, Lock, Thread, get_ident
from collections import deque
from time import monotonic
from uuid import uuid4
from concurrent.futures import Future
from contextlib import contextmanager
from queue import Queue, Empty

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QMessageBox
from shiboken6 import isValid

from app.services.emergency_files import (EmergencyFiles, IdentityContextIncomplete, IdentityCorrespondenceConflict,
    IdentityObservation, PublicationSuperseded, EmergencyQuotaExceeded, encode, export_body, reconcile_groups, validate_entries)
from app.models.recovery import StartupFailure


def command_value(command):
    if command is None:
        return None
    data = {}
    for item in fields(command):
        if item.name == "kind":
            continue
        value = getattr(command, item.name)
        if isinstance(value, Enum):
            value = value.value
        elif hasattr(value, "value"):
            value = value.value
        data[item.name] = value
    return data


def target_value(selection):
    if selection is None:
        return None
    if isinstance(selection, tuple):
        return dict(zip(("store", "character", "conversation"), selection))
    return dict(store=selection.store_id, character=selection.conversation.character_id,
                conversation=selection.conversation.conversation_id.value)


def collect_entries(product):
    entries = []
    intents = product.admission.protected_inputs()
    for revision, text, selection in product.editor.protected_values():
        if any(i.submission.input_revision == revision and i.submission.user_text == text for i in intents):
            continue
        entries.append(dict(key=f"editor:{revision}", kind="editor", target=target_value(selection),
            request=dict(revision=revision), user=text, assistant=None, initial=None, terminal=None, state="UNSENT"))
    for intent in intents:
        accepted = intent.receipt.accepted if intent.receipt is not None else None
        request = dict(submission=intent.submission.submission_id, revision=intent.submission.input_revision)
        if accepted is not None:
            request["request_id"] = accepted.request.request_id
            request["accepted_at_us"] = accepted.accepted_at_us
        entries.append(dict(key=f"input:{intent.submission.submission_id}", kind="input",
            target=target_value(intent.selection), request=request, user=intent.submission.user_text,
            assistant=None, initial=None, terminal=None, state="ACCEPTED_WAIT" if accepted else "UNSENT"))
    for body in product.core.retained_bodies():
        ticket = body.ticket
        entry = dict(key=f"turn:{ticket.turn_id.value}", kind="turn",
            target=dict(store=ticket.store_id, character=ticket.character_id, conversation=ticket.conversation_id.value),
            request=dict(session=ticket.orchestration_session_id, ticket=ticket.ticket_id, turn=ticket.turn_id.value,
                         request_id=body.request_id),
            user=body.user_text, assistant=body.assistant_text, initial=command_value(body.initial_command),
            terminal=command_value(body.terminal_command),
            state="UNKNOWN" if body.result_unknown else "FAILED" if body.save_failed else
                  "RETRY_WAIT" if body.retry_pending else "SAVE_WAIT")
        if body.order is not None:
            entry["order"] = body.order
        entries.append(entry)
    if len(entries) > 256:
        raise ValueError("checkpoint entry capacity")
    return entries


def _operation(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        self.callback_frames += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self.callback_frames -= 1
    return call


class _FileReply:
    """Operation outcome survives a fallible Future notification."""
    def __init__(self):
        self.future, self.finished = Future(), Event()
        self.value, self.error = None, None

    def finish(self, value=None, error=None):
        self.value, self.error = value, error
        self.finished.set()
        try:
            if not self.future.done():
                if error is None:
                    self.future.set_result(value)
                else:
                    self.future.set_exception(error)
        except BaseException:
            pass  # notification loss cannot change the held operation outcome

    def result(self):
        self.finished.wait()
        if self.error is not None:
            raise self.error
        return self.value


class _MaintenanceQueue(Queue):
    def _put(self, item):
        self.queue.append(item)
        item[1]._file_accepted = True


class _FileSession:
    """One FIFO and one synchronized admission/termination boundary."""
    def __init__(self, root):
        self.root = root
        self.entered = _FileReply()
        self.completion = Future()  # existing physical-return notification
        self.returned = Event()
        self.finalized = False
        self.failure = None
        self.completion._file_session = self
        self.condition = Condition(Lock())
        self.commands = deque()
        self.running = self.closing = False
        self.worker_id = None
        self.active = None
        self.completion.add_done_callback(lambda _: self.observe_return())

    def observe_return(self):
        # Called only by the existing native-return observer, independently of
        # whether delivery of its completion Future succeeds.
        self.stop()
        if not self.finalized and self.failure is None:
            self.failure = RuntimeError("file session did not finalize")
        if not self.entered.finished.is_set():
            self.entered.finish(error=RuntimeError("file worker returned before entry"))
        self.returned.set()

    def call(self, operation):
        reply = _FileReply()
        with self.condition:
            if get_ident() == self.worker_id:
                raise RuntimeError("file session synchronous reentry")
            if not self.running or self.closing:
                raise RuntimeError("file session admission closed")
            self.commands.append((operation, reply))
            self.condition.notify()
        return reply.result()

    def stop(self):
        with self.condition:
            self.closing = True
            self.condition.notify_all()

    def serve(self):
        error = RuntimeError("file session worker returned")
        try:
            with EmergencyFiles(self.root).locked():
                with self.condition:
                    self.worker_id, self.running = get_ident(), True
                self.entered.finish()
                while True:
                    with self.condition:
                        self.condition.wait_for(lambda: self.commands or self.closing)
                        if not self.commands:
                            break
                        self.active = self.commands.popleft()
                    operation, reply = self.active
                    try:
                        value = operation()
                    except BaseException as failure:
                        reply.finish(error=failure)
                    else:
                        reply.finish(value)
                    with self.condition:
                        self.active = None
        except BaseException as failure:
            error = failure
            self.failure = failure
            raise
        finally:
            with self.condition:
                self.running, self.closing = False, True
                pending = list(self.commands)
                self.commands.clear()
                if self.active is not None:
                    pending.insert(0, self.active)
                self.active = None
            # No callback runs under the admission lock; reentry is rejected.
            if not self.entered.finished.is_set():
                self.entered.finish(error=error)
            for _, reply in pending:
                if not reply.finished.is_set():
                    reply.finish(error=error)
            self.finalized = True


class EmergencyBackup(QObject):
    """Own only file jobs. Readable backups never settle live persistence duties."""

    def __init__(self, product, *, automatic_start=True):
        super().__init__(product)
        self.product, self.window = product, product.window
        self._retention_label = QLabel(self.window)
        self.window.statusBar().addPermanentWidget(self._retention_label)
        self._retention_action = self.window.menuBar().addAction("移行前backupの保管状態")
        self._retention_action.triggered.connect(self.show_retention)
        self._retention_recheck = self.window.menuBar().addAction("移行前backupを再確認")
        self._retention_recheck.triggered.connect(self.rescan)
        self.session = uuid4().hex
        self._thread_id = get_ident()
        self._revision = 0
        # A new session with no body has nothing to checkpoint. Publishing an
        # initial empty file would delay ordinary close without protecting data.
        self._wanted = encode([])
        self._written = None
        self._pending = None
        self._due = 0
        self._jobs = []
        self._worker = None
        self._maintenance_files = _MaintenanceQueue()
        self._worker_job = None
        self._result = None
        self._result_capacity = False
        self._notification = None
        self._notification_due = 0
        self._launch_uncertain = False
        self._capturing = False
        self._publication_lock = Lock()
        self._capture_due = False
        self._observation_failed = False
        self._driving = False
        self._detached = False
        self.callback_frames = 0
        self.status = "pending"
        self._capacity_failed = False
        self.scan_issues = 0
        self._peer_problems = set()
        self._peer_conflicts = 0
        self.identity_observation = IdentityObservation(frozenset(), False)
        self.recovery = ()
        self.recovery_dialog = None
        self._scan_presented = False
        self._scan_complete = False
        self._db_matches = False
        self.comparison_results = ()
        self._scan_epoch = 0
        self._action_epoch = 0
        self._dispositions_confirmed = False
        self._resume_physical_pending = False
        self._live_source = None
        self._automatic_pending = False
        self._operation_progress = {}
        self._promoting = False
        self._promotion_attempt = None
        self._startup_reentry = None
        self._certificate = None
        self._admission_lease = None
        product.admission._inventory_gate = self
        self._prune_requested = False
        self._storage_retry = None
        self._files_root = product.store.emergency_location
        self._database = self._files_root.parent / "PuellaPartner" / "conversations" / "conversations.sqlite3"
        self.last_file = None
        self.export_status = ""
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.advance)
        self._started = False
        if automatic_start:
            self.start()

    def start(self):
        if self._started:
            return
        self._started = True
        self._jobs.append(("scan", None, None))
        self._timer.start()
        self.capture()
        self.advance()  # start scan immediately; no GUI filesystem wait

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("emergency projection requires GUI thread")

    @property
    def settled(self):
        self._thread()
        return self.maintenance_quiescent and not self._driving

    @property
    def maintenance_quiescent(self):
        """File/notification custody is empty even inside the GUI progress drive."""
        self._thread()
        return (self._worker is None and self._pending is None and not self._jobs
                and self._maintenance_files.empty()
                and self._worker_job is None
                and self._notification is None
                and self._admission_lease is None
                and not self._launch_uncertain
                and not self._capture_due
                and not self.callback_frames and not self._capturing)

    @property
    def message(self):
        retained = self.product.store.retention_message
        if retained:
            return retained
        if self.status == "saved":
            return "自動退避を検証しました。通常DBへの保存完了とは異なります。"
        if self.status == "failed":
            if self._capacity_failed:
                return "自動退避を確認できません。退避領域の容量またはquotaが不足しています。原文を保持しています。空き容量を確保し、本文のコピー・別ファイルへの書出しを利用してください。"
            return "自動退避を確認できません。データを失う可能性があります。本文のコピー・別ファイルへの書出しを利用してください。"
        return "自動退避を準備・処理中です。完了前の本文復旧は保証されません。"

    def show_retention(self):
        QMessageBox.information(self.window, "移行前backupの保管状態",
            (self.product.store.retention_message or
             ("移行前backupの登録はありません。" if self.product.store.phase.value == "READY" else
              "保管情報は未検証です。Storage障害中は正常保管とは扱いません。"))
            + "\nメニューの「移行前backupを再確認」で再検証できます。検知済み障害の解除は次回起動時の完全検証を必要とします。")

    @property
    def recovery_ready(self):
        """Historical unresolved copies cannot reopen persistent product sending."""
        return (self._scan_complete and self.identity_observation.complete and not self.scan_issues
                and not self._resume_physical_pending
                and (not self.recovery or self._db_matches and self._dispositions_confirmed))

    def _remember_identity(self, observation):
        self.identity_observation = observation
        self._peer_problems.update(observation.problems)
        self._peer_conflicts = max(self._peer_conflicts, observation.conflicts)
        self.scan_issues = max(self.scan_issues, len(self._peer_problems) + self._peer_conflicts)
        if observation.issues or not observation.complete:
            self._db_matches = False
            self.comparison_results = ()
            self._automatic_pending = False
        if self.recovery_dialog is not None and isValid(self.recovery_label):
            self._render_recovery_status()

    def capture(self, *, urgent=False):
        self._thread()
        if self._detached or not self._started:
            return
        if self._capturing:
            self._capture_due = True
            self.status = "pending"
            return
        # Never wait for filesystem work on the GUI thread. If an atomic move
        # already owns the publication point, observe again after it returns.
        if not self._publication_lock.acquire(blocking=False):
            self._capture_due = True
            self.status = "pending"
            return
        self._capturing = True
        self._capture_due = False
        try:
            entries = collect_entries(self.product)
            # Incomplete/failed owner observation must never publish an empty tombstone.
            with self.product.core._lock:
                core = self.product.core.observe()
                # Historical records already retain their exact private source;
                # they are AppClose duties, not missing live checkpoint bodies.
                historical = sum(not record["done"] for record in self.product.core._recovery_records.values())
            inputs = self.product.admission.observe()
            if (core.unresolved_logical_tickets - historical > sum(e["kind"] == "turn" for e in entries)
                    or not entries and (inputs.pending_preparations or inputs.pending_private_retention)):
                raise ValueError("incomplete protected-body projection")
            validate_entries(entries)
            if entries and self.product._maintenance is not None and not self.product._maintenance["done"]:
                replacement = self.product._maintenance.get("replacement")
                if replacement is not None:
                    replacement.defer_maintenance()
            raw = encode(entries)
            self._observation_failed = False
            if raw != self._wanted:
                self._revision += 1
                self._wanted = raw
                self._pending = (self._revision, entries, raw)
                self._due = monotonic() + .35
                self.status = "pending"
            elif self._written == raw and self._pending is None and self._worker is None and not self._capture_due:
                self.status = "saved"
            if urgent or any(e["state"] in ("FAILED", "UNKNOWN") for e in entries):
                self._due = 0
        except Exception:
            self._observation_failed = True
            pending = self.product._maintenance
            if pending is not None and not pending["done"] and pending.get("replacement") is not None:
                pending["replacement"].defer_maintenance()
            self._pending = None
            self._wanted = None  # the next successful observation gets a fresh revision
            self.status = "failed"
        finally:
            self._capturing = False
            self._publication_lock.release()

    def _publish_current(self, data, commit):
        # Observation/invalidation and the exclusive rename share one ordering.
        # Hooks, flush, ACL checks and readback run outside this critical section.
        with self._publication_lock:
            if (self._observation_failed or self._capture_due
                    or data[0] != self._revision or data[2] != self._wanted):
                raise PublicationSuperseded()
            commit()

    def retry(self):
        self._thread()
        if self._pending is None and self.status == "failed":
            self._wanted = None  # new revision; older immutable files remain
        self.capture(urgent=True)

    def _enqueue(self, kind, data, callback):
        self._thread()
        if not self._started or self._detached or len(self._jobs) >= 8:
            return False
        self._jobs.append((kind, data, callback))
        if kind in ("admit", "verify_reentry"):
            # Canonical registration survives dequeue, synchronous callbacks
            # and loss of this method's return. A lease alone is not a job.
            data["queued"] = True
        return True

    @_operation
    def export(self, destination, body, callback=None):
        # Freeze canonical text before file dialog / asynchronous callback.
        return self._enqueue("export", (str(destination), body.text), callback)

    def advance(self):
        self._thread()
        if not self._started or self._detached or self._driving or self._capturing:
            return
        self._driving = True
        try:
            retained = self.product.store.retention_message
            self._retention_label.setText("移行前backup: 検証障害・新規操作停止" if not self.product.store.retention_healthy
                                          else "移行前backup: 正式保管・検証済み" if retained else "")
            self._retention_label.setToolTip(retained)
            self.product.advance_schema_maintenance()
            while True:
                try:
                    operation, future = self._maintenance_files.get_nowait()
                except Empty:
                    break
                def complete(success, value, future=future):
                    session = getattr(future, "_file_session", None)
                    if session is not None and session.returned.is_set():
                        # The exact session holds outcome/failure and native
                        # return. This Future is an optional notification only.
                        try:
                            if not future.done():
                                future.set_result(value) if success else future.set_exception(session.failure or OSError("file session failed"))
                        except BaseException:
                            pass
                        return
                    if not future.done():
                        if success:
                            future.set_result(value)
                        else:
                            from app.services.schema_maintenance import MaintenanceBlocked
                            error = MaintenanceBlocked if value == "maintenance_evidence_mismatch" else OSError
                            future.set_exception(error("maintenance file operation failed"))
                self._jobs.append(("maintenance", operation, complete))
            # The file worker retains its mutex until formal Input publication.
            # This is nonblocking GUI observation, not a worker-return receipt.
            lease = self._admission_lease
            if lease is not None and lease["ready"].is_set() and not lease["done"].is_set():
                try:
                    current = self.admission_current(lease["intent"])
                    try:
                        self.product.admission.submit(lease["intent"])
                    except Exception:
                        pass  # exact Input receipt survives caller return loss
                    self.product.editor.recover_acknowledgements()
                    if lease["intent"].receipt is not None and not current and not self._closing(): self.rescan()
                finally:
                    # IN_PROGRESS / an exception before publication still owns
                    # the same worker and mutex. Retry exact receipt publication,
                    # never release a permit whose Input result is unknown.
                    if lease["intent"].receipt is not None:
                        lease["done"].set()
            if self._capture_due:
                self.capture(urgent=True)
            if self._worker is not None:
                if self._launch_uncertain and self._worker.ident is None:
                    return  # an exception without acceptance evidence is not rejection
                if self._worker.is_alive():
                    return  # result publication is not physical return evidence
                kind, data, callback, success, result = self._result or (*self._worker_job, False, None)
                if kind == "maintenance" and isinstance(getattr(data, "__self__", None), _FileSession):
                    data.__self__.observe_return()
                self._worker = None
                self._worker_job = None
                self._launch_uncertain = False
                self._result = None
                if kind == "admit" and not data["ready"].is_set():
                    # The exact worker returned without publishing a permit.
                    data["valid"] = False
                    data["ready"].set()
                if kind == "backup":
                    if isinstance(result, IdentityObservation):
                        self._remember_identity(result)
                    if success:
                        self._written = data[2]
                        self.last_file = result
                        self._live_source = (result, dict(session=self.session, revision=data[0], entries=data[1]))
                    if data[2] == self._wanted:
                        self.status = "saved" if success and not self._observation_failed else "failed"
                        self._capacity_failed = self._result_capacity or result is StartupFailure.CAPACITY
                elif kind == "scan":
                    current = data is None or data == self._scan_epoch
                    if not current:
                        success = False
                    self._scan_complete = current
                    if success:
                        self.recovery, issues, observation, certificate = result
                        self._certificate = certificate
                        self.scan_issues = issues
                        self._peer_problems.clear()
                        self._peer_conflicts = 0
                        self._remember_identity(observation)
                        self._automatic_pending = bool(self.recovery) and not issues and observation.complete
                    else:
                        if current:
                            self.scan_issues = 1
                    if (self.recovery or self.scan_issues or not self.identity_observation.complete) and not self._scan_presented:
                        self._scan_presented = True
                        self.show_recovery()
                if callback is not None:
                    self._notification = (callback, success, result)
                self.window.chat_quiescence_changed.emit()
                self.window._refresh_chat_panel_state()
            startup = getattr(self.window, "persistent_startup", None)
            startup_observed = (startup is None or startup._start_result is not None
                and startup.settings is not None and not startup._driving and not startup.callback_frames)
            if (self._automatic_pending and startup_observed and self._worker is None and not self._jobs
                    and self.product.store.phase.value in ("READY", "RECOVERY") and not self._closing()):
                from app.models.recovery import RecoveryAction
                self._automatic_pending = False
                self._queue_recovery(RecoveryAction.CHECK, include_live=False, automatic=True)
            if (startup_observed and self.recovery_ready and not self.recovery and self.product.store.phase.value == "RECOVERY"
                    and self._worker is None and not self._jobs and self._notification is None and not self._closing()):
                self._promote(None)
            if (not self._prune_requested and self.recovery_ready and self._worker is None
                    and not self._jobs and self._notification is None and not self._closing()
                    and self.product.store.phase.value == "READY"):
                self._prune_requested = True
                self.prune_recovery()
            if self._notification is not None:
                if monotonic() < self._notification_due:
                    return
                callback, success, result = self._notification
                self.callback_frames += 1
                try:
                    callback(success, result)
                except Exception:
                    self._notification_due = monotonic() + .25
                    return  # retry notification only, never repeat the file job
                else:
                    self._notification = None
                finally:
                    self.callback_frames -= 1
                # A recovered callback can be the final remaining duty after
                # storage has closed. Wake AppClose after its acknowledgement;
                # it re-reads the barrier from its queued, outside-frame drive.
                self.window.chat_quiescence_changed.emit()
            if (self._resume_physical_pending and self._db_matches and self._dispositions_confirmed
                    and self._worker is None and self._notification is None and not self._closing()
                    and self.product.store.phase.value in ("READY", "UPGRADE_REQUIRED")):
                duties = self.product.core.observe()
                execution = self.product.adapter.observe_shutdown()
                if (not any((duties.unresolved_logical_tickets, duties.pending_physical_work,
                            duties.pending_handoffs, duties.pending_private_retention))
                        and not execution.progress_pending and not execution.pending_registry_retirements):
                    self._resume_physical_pending = False
                    self.window.chat_quiescence_changed.emit()
                    self.window._refresh_chat_panel_state()
            self._resume_startup()
            job = None
            if self._pending is not None and not self._capture_due and monotonic() >= self._due:
                job = ("backup", self._pending, None)
                self._pending = None
            elif self._jobs:
                job = self._jobs.pop(0)
            if job is not None:
                self._worker_job = job  # retain exact job through result/return loss
                kind, data, callback = job
                def run():
                    success, result = False, None
                    self._result_capacity = False
                    try:
                        if kind == "maintenance":
                            result = data()
                        elif kind == "backup":
                            files = EmergencyFiles(self._files_root, publication=lambda commit: self._publish_current(data, commit))
                            files.writer_version = 2
                            result = files.publish(self.session, data[0], data[1])
                        elif kind == "scan":
                            from app.services.recovery_workflow import inventory_certificate
                            observations = []
                            files = EmergencyFiles(self._files_root)
                            with files.locked():
                                recovery, issues = files.scan(self.session, on_observation=observations.append)
                                refs = [(str(p), e) for p, v in recovery for e in v["entries"]]
                                result = (recovery, issues, observations[0], inventory_certificate(files, self.session, refs))
                                if self.product.store.phase.value == "READY":
                                    self.product.store.verify_retention()
                        elif kind == "export":
                            result = export_body(*data)
                        elif kind == "reconcile":
                            deadline = monotonic() + 5
                            observations = []
                            results = reconcile_groups(self._database, data,
                                files=EmergencyFiles(self._files_root), batch_deadline=deadline,
                                on_observation=observations.append)
                            result = (results, observations[0])
                        elif kind == "recover":
                            from app.services.recovery_workflow import operate
                            result = operate(self, data["refs"], data["action"], automatic=data["automatic"], progress=data["progress"], certification=data)
                        elif kind in ("verify_ready", "verify_reentry", "admit"):
                            from app.services.recovery_workflow import inventory_certificate
                            files = EmergencyFiles(self._files_root)
                            with files.locked():
                                current = inventory_certificate(files, self.session, data["refs"])
                                result = (current is not None and current == data["certificate"]
                                          and (kind == "verify_reentry" and self.product.store.phase.value == "UPGRADE_REQUIRED"
                                               or self.product.store.verify_retention()))
                                if kind == "admit":
                                    data["valid"] = result
                                    data["ready"].set()
                                    data["done"].wait()  # GUI never waits; AppClose owns this exact worker
                        elif kind == "retire_store":
                            store, settings = data
                            if settings is not None:
                                settings.close()
                                while not settings.physically_closed:
                                    from time import sleep
                                    sleep(.05)
                            store.close()
                        elif kind == "promote":
                            from app.models.recovery import RecoveryAction
                            from app.services.recovery_workflow import submit_and_wait
                            files = EmergencyFiles(self._files_root)
                            from pathlib import Path
                            with files.locked():
                                from app.services.recovery_workflow import inventory_certificate
                                if data["certificate"] is None or inventory_certificate(files, self.session, data["refs"]) != data["certificate"]:
                                    raise ValueError("recovery inventory changed before READY")
                                record = None
                                try:
                                    if data["ref"] is None:
                                        entry = dict(key="editor:0", kind="editor", target=None, request=dict(revision=0), user="", assistant=None,
                                            initial=None, terminal=None, state="UNSENT")
                                        record = self.product.core.prepare_recovery(RecoveryAction.OPEN_NORMAL, entry)
                                        self.product.core.seal_empty_recovery(record, files)
                                    else:
                                        path, entry = data["ref"]
                                        record = self.product.core.prepare_recovery(RecoveryAction.OPEN_NORMAL, entry)
                                        self.product.core.seal_recovery(record, files, Path(path), entry)
                                        self.product.core.seal_recovery_inventory(record, files, self.session, data["refs"], data["certificate"])
                                except BaseException:
                                    if record is not None:
                                        self.product.core.cancel_unaccepted_recovery(record)
                                    raise
                                result = (record, submit_and_wait(self.product.core, record))
                        elif kind == "prune":
                            from app.services.emergency_disposition import prune
                            from app.services.recovery_workflow import operate
                            from app.models.recovery import RecoveryAction
                            def confirm(path, entry, state):
                                outcomes = operate(self, [(str(path), entry)], RecoveryAction.CHECK)
                                data.extend(outcomes)
                                return bool(outcomes and outcomes[0][3] in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED"))
                            result = prune(EmergencyFiles(self._files_root), current_session=self.session, confirm=confirm)
                        success = True
                    except (IdentityContextIncomplete, IdentityCorrespondenceConflict) as error:
                        result = error.observation
                        self._result_capacity = getattr(error, "failure", None) is StartupFailure.CAPACITY
                        if kind == "recover":
                            data["capacity_failed"] = self._result_capacity
                            result = tuple(data["progress"])
                    except Exception as error:
                        if kind == "maintenance":
                            from app.services.schema_maintenance import MaintenanceBlocked
                            if isinstance(error, MaintenanceBlocked):
                                result = "maintenance_evidence_mismatch"
                        import errno
                        capacity = isinstance(error, EmergencyQuotaExceeded) or isinstance(error, OSError) and (
                            error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112))
                        if kind == "recover":
                            data["capacity_failed"] = capacity
                            result = tuple(data["progress"])
                        elif capacity:
                            result = StartupFailure.CAPACITY
                        pass  # body/paths/raw exceptions never go to logs
                    if kind == "admit" and not data["ready"].is_set():
                        data["valid"] = False
                        data["ready"].set()
                        data["done"].wait()
                    self._result = (kind, data, callback, success, result)
                try:
                    worker = Thread(target=run, name="puella-emergency-file", daemon=False)
                except Exception:
                    # Construction cannot start a native Thread. Admission can
                    # reject; other file duties keep their exact unstarted job.
                    self._worker_job = None
                    if kind == "admit":
                        data["valid"] = False
                        data["ready"].set()
                        self._notification = (callback, False, None)
                    else:
                        self._jobs.insert(0, job)
                    return
                self._worker = worker  # exact duty before thread start
                try:
                    worker.start()
                except Exception:
                    # If start returned with an error after acceptance, retain
                    # the same worker and observe actual return, never resubmit.
                    if worker.ident is None:
                        self._launch_uncertain = True
                        self.status = "failed"
        finally:
            self._driving = False

    def maintenance_file_call(self, operation):
        """Store QThread rendezvous with the existing serial file worker.

        The Future is published only after native file-worker return; accepted
        jobs remain exit obligations through the existing emergency barrier.
        """
        if get_ident() in (getattr(self, "_thread_id", None), getattr(getattr(self, "_worker", None), "ident", None)):
            raise RuntimeError("GUI/file worker cannot wait for file operations")
        future = Future()
        self._maintenance_files.put((operation, future))
        return future.result()

    @contextmanager
    def maintenance_file_session(self):
        """One existing file-worker duty holds exclusion through SQL/cleanup.

        Only the Store thread waits for file replies; this worker never waits
        for a Store Future or executes SQL. Exit still waits for the existing
        native-return/notification barrier, including notification return loss.
        """
        if get_ident() in (getattr(self, "_thread_id", None), getattr(getattr(self, "_worker", None), "ident", None)):
            raise RuntimeError("GUI/file worker cannot wait for a file session")
        session = _FileSession(self._files_root)
        item = (session.serve, session.completion)
        try:
            self._maintenance_files.put(item)
        except BaseException:
            with self._maintenance_files.mutex:
                accepted = (getattr(session.completion, "_file_accepted", False)
                            or any(value is item for value in self._maintenance_files.queue))
                if accepted:
                    self._maintenance_files.not_empty.notify()
            if not accepted:
                session.stop()
                raise
        try:
            session.entered.result()
            yield session.call
        finally:
            session.stop()
            session.returned.wait()  # notification remains an EmergencyBackup duty
            if session.failure is not None:
                raise session.failure

    @_operation
    def show_recovery(self):
        self._thread()
        if self.recovery_dialog is None:
            dialog = QDialog(self.window)
            dialog.setWindowTitle("退避データの復旧")
            dialog.resize(720, 320)
            layout = QVBoxLayout(dialog)
            self.recovery_label = QLabel(dialog)
            self.recovery_label.setWordWrap(True)
            layout.addWidget(self.recovery_label)
            row = QHBoxLayout()
            self.review_button = QPushButton("本文を確認・コピー・書出し", dialog)
            self.compare_button = QPushButton("元のDBと照合する", dialog)
            self.rescan_button = QPushButton("再確認", dialog)
            self.restore_button = QPushButton("元の会話へ復旧する", dialog)
            self.abandon_button = QPushButton("復旧を断念する", dialog)
            self.prune_button = QPushButton("30日経過した解決済みコピーを整理", dialog)
            self.open_button = QPushButton("元の会話を開く", dialog)
            self.review_button.clicked.connect(self.inspect_recovery)
            self.compare_button.clicked.connect(self.compare_recovery)
            self.rescan_button.clicked.connect(self.rescan)
            self.restore_button.clicked.connect(self.restore_recovery)
            self.abandon_button.clicked.connect(self.abandon_recovery)
            self.prune_button.clicked.connect(self.prune_recovery)
            self.open_button.clicked.connect(self.open_original)
            for button in (self.review_button, self.compare_button, self.rescan_button):
                button.setAutoDefault(False)
                row.addWidget(button)
            layout.addLayout(row)
            row = QHBoxLayout()
            for button in (self.restore_button, self.abandon_button, self.open_button):
                button.setAutoDefault(False)
                row.addWidget(button)
            layout.addLayout(row)
            row = QHBoxLayout()
            self.prune_button.setAutoDefault(False)
            row.addWidget(self.prune_button)
            dismiss = QPushButton("後で確認する", dialog)
            dismiss.clicked.connect(dialog.reject)
            row.addWidget(dismiss)
            layout.addLayout(row)
            self.recovery_dialog = dialog
        self._render_recovery_status()
        self.review_button.setEnabled(bool(self.recovery))
        self.compare_button.setEnabled(bool(self.recovery))
        self.recovery_dialog.show()

    def _render_recovery_status(self):
        results, identity = self.comparison_results, self.identity_observation
        labels = {"ALREADY_SAVED": "同じTurnのDB保存を確認（再送不要）", "DRAFT": "未送信本文（書出し可能）",
            "ABSENT": "Turn不在（再書込みは未許可）", "PENDING": "DB保存途中（自動retry禁止）",
            "CONFLICT": "本文・操作identity不一致", "TARGET_MISMATCH": "元の会話が不一致・不在",
            "UNAVAILABLE": "DB照合不可", "UNTARGETED": "元の会話未確定"}
        text = ("\n".join(f"{labels[code]}: {results.count(code)}件" for code in sorted(set(results)))
            if results else f"未確認の退避データ: {len(self.recovery)}件。読めない・不完全な記録: {self.scan_issues}件。\n"
            "元Character・Conversation・Turnを確認し、DBとの一致を照合します。自動書戻し・再送・削除は行いません。")
        text += (f"\n観測したcheckpoint/peer読取・schema・partial問題: {len(identity.problems)}件。"
            f"identity観測: {'完全' if identity.complete else '不完全'}。対応矛盾のある証拠群: {identity.conflicts}件。"
            f"保持中の観測issue: {self.scan_issues}件。")
        if not self.recovery_ready:
            text += "\n未復旧データがあるため保存付き送信を閉じています。原文の書出しと安全な終了は利用できます。"
        self.recovery_label.setText(text)
        if hasattr(self, "restore_button"):
            enabled = not self._closing() and self._worker is None and not self._jobs and self._notification is None
            self.restore_button.setEnabled(enabled and bool(self._source_refs(True)))
            self.abandon_button.setEnabled(enabled and bool(self._source_refs(True)))
            self.rescan_button.setEnabled(not self._closing())
            self.prune_button.setEnabled(enabled)
            self.open_button.setEnabled(enabled and self.recovery_ready)

    def recovery_bodies(self):
        from app.services.unsaved_data_ux import BodySnapshot
        result = []
        sources = self.recovery + ((self._live_source,) if self._live_source is not None else ())
        for path, snapshot in sources:
            for entry in snapshot["entries"]:
                target = entry["target"]
                label = (f"{target['character']} / {target['conversation']}" if target else "元の会話未確定")
                for role in ("user", "assistant"):
                    if entry[role] is not None:
                        result.append(BodySnapshot(("recovery", path.name, entry["key"], role),
                            f"退避 {entry['state']}・{role}（{label}）", entry[role]))
        return tuple(result)

    @_operation
    def inspect_recovery(self):
        self.product.ux.inspect_external(self.recovery_bodies())

    @_operation
    def compare_recovery(self):
        if not self.compare_button.isEnabled():
            return
        # Freeze each file's evidence separately. Revalidate at the DB boundary;
        # corruption in one copy must not suppress a valid independent copy.
        self._db_matches = False  # pending verification is never a saved-state proof
        entries = json.loads(encode([(snapshot["session"], snapshot["entries"])
                                     for _path, snapshot in self.recovery]))
        self.compare_button.setEnabled(False)
        def complete(success, observation):
            if not isValid(self.recovery_label):
                return
            results, identity = observation if success else ((), IdentityObservation(frozenset(), False))
            self._remember_identity(identity)
            self.comparison_results = results if success else ()
            self._db_matches = bool(success and identity.complete and not self.scan_issues and results
                                    and all(code == "ALREADY_SAVED" for code in results))
            if self._db_matches and not self._closing():
                from app.models.recovery import RecoveryAction
                self._queue_recovery(RecoveryAction.CHECK, include_live=False)
            self._render_recovery_status()
            self.compare_button.setEnabled(True)
            self.window._refresh_chat_panel_state()
        if not self._enqueue("reconcile", entries, complete):
            self.compare_button.setEnabled(True)

    def _closing(self):
        return self.product.shutdown.observe().shutdown_started or self.product.core._shutdown

    def _source_refs(self, include_live):
        sources = list(self.recovery)
        if include_live and self._live_source is not None and self._live_source[1]["entries"]:
            sources.append(self._live_source)
        return json.loads(encode([(str(path), entry) for path, value in sources for entry in value["entries"]]))

    def _queue_recovery(self, action, *, include_live=True, automatic=False, refs=None):
        if self._closing(): return False
        refs = self._source_refs(include_live) if refs is None else refs
        if not refs: return False
        if self.product.store.phase.value not in ("READY", "RECOVERY"):
            return self.retry_storage(lambda: self._queue_recovery(action, include_live=include_live, automatic=automatic, refs=refs))
        self._action_epoch += 1
        epoch = self._action_epoch
        self._db_matches = self._dispositions_confirmed = False
        self._certificate = None
        self._resume_physical_pending = True
        if not automatic and action.value in ("RESTORE", "ABANDON"):
            # Recovery does not authorize a previously held request to enter a
            # provider when its predecessor becomes resolved. Fence it through
            # the existing Input/Binding owner before completing that predecessor.
            self.product.admission.selection_changed(expected=self.product.binding.navigation_identity)
        startup = getattr(self.window, "persistent_startup", None)
        previous = getattr(startup, "_recovery_entry", None)
        entry = None
        if startup is not None and (self.product.store.phase.value == "RECOVERY"
                or startup._entry_pending and previous is not None and previous.record is not None
                and previous.store is self.product.store):
            entry = startup.capture_recovery_entry((self._scan_epoch, epoch), None)
            if entry is not None and self.product.store.phase.value == "READY":
                # A current CHECK/explicit action renews inventory coverage of
                # the same completed OPEN_NORMAL, with its own Startup effect.
                entry.record, entry.result = previous.record, previous.result
        progress = []
        data = dict(refs=refs, action=action, automatic=automatic, progress=progress)
        def complete(success, outcomes):
            outcomes = outcomes or ()
            for record, result, confirmed, state in outcomes:
                if confirmed and state == "ABANDONED" and not record["done"] and record.get("source_session") == self.session:
                    source = self.product.core.recovery_source(record)
                    if source is not None and source["kind"] == "input" and not self.product.admission.abandon_recovered(self.product.core, record):
                        raise RuntimeError("exact input recovery handoff pending")
                    self.product.editor.abandon_recovered(self.product.core, record)
                if confirmed and not self.product.core.finish_recovery(record, disposition_confirmed=True):
                    raise RuntimeError("exact recovery handoff pending")
            if epoch != self._action_epoch: return
            final = bool(success and data.get("certificate") is not None and outcomes and not self.scan_issues and self.identity_observation.complete
                and self._scan_complete and all(confirmed and state in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED") for _, _, confirmed, state in outcomes))
            self._certificate = data.get("certificate") if final else None
            if entry is not None:
                entry.certificate = self._certificate
            if self.recovery_dialog is not None and isValid(self.recovery_label):
                all_abandoned = final and all(state == "ABANDONED" for _, _, _, state in outcomes)
                message = ("復旧断念の対象とDB状態を確認しました。原文コピーは保持しています。" if all_abandoned else
                    "元のDB保存を確認しました。復旧と保存先の確認が完了しました。原文コピーは保持しています。")
                self.recovery_label.setText(message if final else
                    "容量またはquotaが不足し、復旧の永続記録を確認できません。原文を保持し、送信を停止しています。" if data.get("capacity_failed") else
                    "復旧確認は未完了です。原文を保持しています。PENDINGの断念は次回起動の処理完了まで送信を再開しません。")
            if final and self.product.store.phase.value == "RECOVERY" and not self._closing():
                self._promote(refs[0], entry=entry)
            elif final and not self._closing():
                if entry is not None:
                    self._startup_reentry = entry
                self._verify_ready(refs, entry=entry)
            elif success and data.get("certificate") is None and all(state in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED") for _, _, _, state in outcomes):
                self.rescan()  # new copies are checked, never added to this consent
            self.window._refresh_chat_panel_state()
        queued = self._enqueue("recover", data, complete)
        self.advance()
        return queued

    @_operation
    def rescan(self):
        if self._closing(): return False
        self._scan_epoch += 1
        self._scan_complete = False
        self._db_matches = self._dispositions_confirmed = False
        self._certificate = None
        self._action_epoch += 1
        return self._enqueue("scan", self._scan_epoch, None)

    @_operation
    def restore_recovery(self):
        from app.models.recovery import RecoveryAction
        return self._queue_recovery(RecoveryAction.RESTORE)

    @_operation
    def abandon_recovery(self, *, confirmed=False):
        from app.models.recovery import RecoveryAction
        if self._closing(): return False
        refs = self._source_refs(True)
        epoch = self._action_epoch
        if not confirmed:
            answer = QMessageBox.question(self.window, "復旧を断念する", "選択中の退避記録の復旧を断念します。原文は直ちに消しません。保存途中のTurnは次回起動で確認を終えるまで会話を再開できません。解決確認から30日後に安全な整理の対象になります。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes: return False
        if epoch != self._action_epoch or self._closing(): return False
        return self._queue_recovery(RecoveryAction.ABANDON, refs=refs)

    def _promote(self, ref, *, entry=None):
        attempt = (self.product.store.owner_session_id, self._scan_epoch, self._action_epoch)
        if self._promoting or self._promotion_attempt == attempt: return
        self._promotion_attempt = attempt
        self._promoting = True
        startup = getattr(self.window, "persistent_startup", None)
        if entry is None and startup is not None and ref is None:
            entry = startup.capture_recovery_entry(attempt[1:], self._certificate)
        def complete(success, value):
            if value is not None:
                record, receipt = value
                if not self.product.core.finish_recovery(record, disposition_confirmed=True):
                    raise RuntimeError("normal promotion handoff pending")
            self._promoting = False
            if not success or value is None or value[1].code not in ("READY", "UPGRADE_REQUIRED"):
                if not self._closing(): self.rescan()
                return
            if self._closing() or attempt != (self.product.store.owner_session_id, self._scan_epoch, self._action_epoch): return
            self._db_matches = self._dispositions_confirmed = True
            if entry is not None and not entry.accepted:
                entry.record, entry.result = value
                self._startup_reentry = entry
                self._db_matches = self._dispositions_confirmed = False
                self._verify_ready(self._source_refs(False), entry=entry)
        self._enqueue("promote", dict(ref=ref, refs=self._source_refs(False), certificate=self._certificate), complete)

    def _resume_startup(self):
        entry = self._startup_reentry
        if (entry is None or self._closing()
                or self._worker is not None or self._notification is not None or self._jobs
                or self._pending is not None or self._capture_due):
            return
        startup = getattr(self.window, "persistent_startup", None)
        if startup is not None:
            if (entry.epoch != (self._scan_epoch, self._action_epoch)
                    or entry.store is not self.product.store or startup._recovery_entry is not entry
                    or not entry.accepted and (not startup._effect_current(entry.effect)
                        or startup._view_revision != entry.view_revision)):
                self._startup_reentry = None  # expired notification, never a new navigation
                return
            if not entry.verified:
                try:
                    self._verify_ready(self._source_refs(False), entry=entry)
                except Exception:
                    pass  # canonical queued marker retains the same file check
                return
            if not self.recovery_ready:
                return
            try:
                accepted = startup.reenter_after_recovery(entry)
            except Exception:
                return  # retain the same notification; never repeat OPEN_NORMAL
            if accepted:
                self._startup_reentry = None

    def _verify_ready(self, refs, *, entry=None):
        epoch = (self._scan_epoch, self._action_epoch)
        def complete(success, valid):
            if epoch != (self._scan_epoch, self._action_epoch) or self._closing(): return
            if success and valid:
                self._db_matches = self._dispositions_confirmed = True
                if entry is not None:
                    entry.verified = True
            else:
                self.rescan()
        if entry is None:
            self._enqueue("verify_ready", dict(refs=refs, certificate=self._certificate), complete)
        else:
            if entry.verification is None:
                entry.verification = dict(refs=refs, certificate=entry.certificate, queued=False)
            if not entry.verification["queued"]:
                self._enqueue("verify_reentry", entry.verification, complete)

    def admission_current(self, intent):
        lease = self._admission_lease
        if lease is None: return False
        startup, view = lease["startup"], lease["view"]
        current = startup._view_confirmation if startup is not None else None
        # Pure values only: this runs inside the existing Store admission lock.
        # An unchanged view may refresh its confirmation object on a progress
        # tick; generation/revision/history and exact bindings must still match.
        view_current = startup is None or (view is not None and current is not None
            and startup._ready and not startup._closing and not startup._effect_depth
            and startup._generation == view.effect.generation and startup._view_revision == view.view_revision
            and current.effect.generation == view.effect.generation
            and current.effect.navigation is view.effect.navigation and current.effect.binding == view.effect.binding
            and current.view_revision == view.view_revision and current.selection is view.selection
            and current.activation is view.activation and current.history is view.history)
        return bool(lease["intent"] is intent and lease["ready"].is_set()
            and lease["valid"] and not lease["done"].is_set() and not self.product.core._shutdown
            and lease["epoch"] == (self._scan_epoch, self._action_epoch)
            and self.recovery_ready and view_current)

    @_operation
    def request_admission(self, intent):
        """Freeze a user send; approval is consumed by exact Input publication."""
        self._thread()
        if self.admission_current(intent): return True
        prior = self._admission_lease
        if prior is not None and prior["intent"] is intent and not prior["done"].is_set():
            return False if prior["ready"].is_set() else None
        if self._closing() or not self.recovery_ready or prior is not None and not prior["done"].is_set(): return False
        startup = getattr(self.window, "persistent_startup", None)
        view = startup.capture_send_view() if startup is not None else None
        if startup is not None and view is None: return False
        lease = dict(intent=intent, ready=Event(), done=Event(), valid=False, queued=False,
            refs=self._source_refs(False), certificate=self._certificate,
            startup=startup, view=view,
            epoch=(self._scan_epoch, self._action_epoch))
        self._admission_lease = lease
        def complete(success, result):
            if not lease["done"].is_set():
                raise RuntimeError("Input admission receipt is not settled")
            if self._admission_lease is lease: self._admission_lease = None
        try:
            self._enqueue("admit", lease, complete)
        except Exception:
            pass  # reconcile registration, not the fallible caller return
        # Enqueue is synchronous on this owner thread. Check the actual queue as
        # well, covering failure between append and registration publication.
        if not lease["queued"]:
            lease["queued"] = any(kind == "admit" and data is lease for kind, data, _ in self._jobs)
            if self._worker_job is not None and self._worker_job[0] == "admit" and self._worker_job[1] is lease:
                lease["queued"] = True
        if not lease["queued"]:
            lease["done"].set()
            complete(False, None)
            return False  # Input owner publishes canonical REJECTED; retain draft
        return None

    @_operation
    def retry_storage(self, continuation=None):
        if self._closing() or self._worker is not None or self._storage_retry is not None: return False
        old = self.product.store
        if old.phase.value in ("STARTING", "NOT_STARTED"): return False
        startup = getattr(self.window, "persistent_startup", None)
        settings = startup.settings_worker if startup is not None else None
        transition = {}
        self._storage_retry = transition  # before callback-capable enqueue/return
        def complete(success, _result):
            if not success or self._closing():
                self._storage_retry = None
                return
            from app.services.conversation_store import ConversationStore
            replacement = transition.get("replacement")
            if replacement is None:
                replacement = ConversationStore(app_root=old._app_root)
                transition["replacement"] = replacement
            # Register every owner before thread start; a fallible start/adoption
            # must never leave a native Store outside AppClose's owner set.
            self.product.replace_closed_store(replacement)
            if self._closing():
                self._storage_retry = None
                return  # every retained replacement duty is already in AppClose
            try:
                if replacement.phase.value == "NOT_STARTED":
                    if old.store_id is None:
                        replacement.start(recovery=True)
                    else:
                        replacement.start_recovery(old.store_id)
            finally:
                if startup is not None:
                    startup._start = replacement._start_future
            if continuation is not None:
                def resume():
                    if self._closing(): return
                    if replacement.phase.value == "STARTING":
                        QTimer.singleShot(50, self, resume)
                    elif replacement.phase.value in ("READY", "RECOVERY"):
                        continuation()
                QTimer.singleShot(0, self, resume)
            self.rescan()
            self._storage_retry = None
        try:
            accepted = self._enqueue("retire_store", (old, settings), complete)
        except BaseException:
            # If publication never happened there is no accepted retirement;
            # otherwise keep the same transition through notification return loss.
            if not any(kind == "retire_store" and callback is complete for kind, data, callback in self._jobs):
                if self._worker_job is None or self._worker_job[2] is not complete:
                    self._storage_retry = None
            raise
        if not accepted:
            self._storage_retry = None
        return accepted

    @_operation
    def open_original(self):
        if self._closing() or not self.recovery_ready: return False
        refs = self._source_refs(True)
        target = next((entry["target"] for _, entry in refs if entry["target"] is not None), None)
        if target is None: return False
        from app.models.conversation import ConversationId
        startup = getattr(self.window, "persistent_startup", None)
        if startup is not None:
            from app.services.user_settings import ConversationRef
            self._resume_startup()
            return startup.open_recovered(ConversationRef(target["store"], target["character"], ConversationId(target["conversation"])))
        else:
            self.window.open_conversation(ConversationId(target["conversation"]), character_id=target["character"])
        return True

    @_operation
    def prune_recovery(self):
        if self._closing(): return False
        progress = []
        def complete(success, result):
            for record, _, confirmed, _ in progress:
                self.product.core.finish_recovery(record, disposition_confirmed=confirmed)
            if self.recovery_dialog is not None and isValid(self.recovery_label):
                self.recovery_label.setText("安全に確認できたコピーの整理が完了しました。未解決・生存する保存責任者の記録は保持しています。" if success else "安全な整理を確認できません。コピーを保持しています。")
            if success and result:
                self.rescan()
        return self._enqueue("prune", progress, complete)

    def detach(self):
        if not self.settled:
            raise RuntimeError("emergency file worker remains")
        self._detached = True
        self._timer.stop()
