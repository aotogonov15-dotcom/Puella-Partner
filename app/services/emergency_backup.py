"""GUI snapshot projection and one serial file worker, separate from DB owners."""

from dataclasses import fields
from enum import Enum
from functools import wraps
import json
from threading import Lock, Thread, get_ident
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout
from shiboken6 import isValid

from app.services.emergency_files import (EmergencyFiles, IdentityContextIncomplete, IdentityCorrespondenceConflict,
    IdentityObservation, PublicationSuperseded, encode, export_body, reconcile_groups, validate_entries)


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
        entries.append(dict(key=f"turn:{ticket.turn_id.value}", kind="turn",
            target=dict(store=ticket.store_id, character=ticket.character_id, conversation=ticket.conversation_id.value),
            request=dict(session=ticket.orchestration_session_id, ticket=ticket.ticket_id, turn=ticket.turn_id.value,
                         request_id=body.request_id),
            user=body.user_text, assistant=body.assistant_text, initial=command_value(body.initial_command),
            terminal=command_value(body.terminal_command),
            state="UNKNOWN" if body.result_unknown else "FAILED" if body.save_failed else
                  "RETRY_WAIT" if body.retry_pending else "SAVE_WAIT"))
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


class EmergencyBackup(QObject):
    """Own only file jobs. Readable backups never settle live persistence duties."""

    def __init__(self, product):
        super().__init__(product)
        self.product, self.window = product, product.window
        self.session = uuid4().hex
        self._thread_id = get_ident()
        self._revision = 0
        # A new session with no body has nothing to checkpoint. Publishing an
        # initial empty file would delay ordinary close without protecting data.
        self._wanted = encode([])
        self._written = None
        self._pending = None
        self._due = 0
        self._jobs = [("scan", None, None)]
        self._worker = None
        self._result = None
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
        self._files_root = product.store.emergency_location
        self._database = self._files_root.parent / "PuellaPartner" / "conversations" / "conversations.sqlite3"
        self.last_file = None
        self.export_status = ""
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.advance)
        self._timer.start()
        self.capture()
        self.advance()  # start scan immediately; no GUI filesystem wait

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("emergency projection requires GUI thread")

    @property
    def settled(self):
        self._thread()
        return (self._worker is None and self._pending is None and not self._jobs
                and self._notification is None
                and not self._launch_uncertain
                and not self._capture_due
                and not self.callback_frames and not self._capturing and not self._driving)

    @property
    def message(self):
        if self.status == "saved":
            return "自動退避を検証しました。通常DBへの保存完了とは異なります。"
        if self.status == "failed":
            return "自動退避を確認できません。データを失う可能性があります。本文のコピー・別ファイルへの書出しを利用してください。"
        return "自動退避を準備・処理中です。完了前の本文復旧は保証されません。"

    @property
    def recovery_ready(self):
        """Historical unresolved copies cannot reopen persistent product sending."""
        return (self._scan_complete and self.identity_observation.complete and not self.scan_issues
                and (not self.recovery or self._db_matches))

    def _remember_identity(self, observation):
        self.identity_observation = observation
        self._peer_problems.update(observation.problems)
        self._peer_conflicts = max(self._peer_conflicts, observation.conflicts)
        self.scan_issues = max(self.scan_issues, len(self._peer_problems) + self._peer_conflicts)
        if observation.issues or not observation.complete:
            self._db_matches = False
            self.comparison_results = ()
        if self.recovery_dialog is not None and isValid(self.recovery_label):
            self._render_recovery_status()

    def capture(self, *, urgent=False):
        self._thread()
        if self._detached:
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
            core = self.product.core.observe()
            inputs = self.product.admission.observe()
            if (core.unresolved_logical_tickets > sum(e["kind"] == "turn" for e in entries)
                    or not entries and (inputs.pending_preparations or inputs.pending_private_retention)):
                raise ValueError("incomplete protected-body projection")
            validate_entries(entries)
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
        if self._detached or len(self._jobs) >= 8:
            return False
        self._jobs.append((kind, data, callback))
        return True

    @_operation
    def export(self, destination, body, callback=None):
        # Freeze canonical text before file dialog / asynchronous callback.
        return self._enqueue("export", (str(destination), body.text), callback)

    def advance(self):
        self._thread()
        if self._detached or self._driving or self._capturing:
            return
        self._driving = True
        try:
            if self._capture_due:
                self.capture(urgent=True)
            if self._worker is not None:
                if self._launch_uncertain and self._worker.ident is None:
                    return  # an exception without acceptance evidence is not rejection
                if self._worker.is_alive():
                    return  # result publication is not physical return evidence
                kind, data, callback, success, result = self._result or ("unknown", None, None, False, None)
                self._worker = None
                self._launch_uncertain = False
                self._result = None
                if kind == "backup":
                    if isinstance(result, IdentityObservation):
                        self._remember_identity(result)
                    if success:
                        self._written = data[2]
                        self.last_file = result
                    if data[2] == self._wanted:
                        self.status = "saved" if success and not self._observation_failed else "failed"
                elif kind == "scan":
                    self._scan_complete = True
                    if success:
                        self.recovery, issues, observation = result
                        self.scan_issues = max(self.scan_issues, issues)
                        self._remember_identity(observation)
                    else:
                        self.scan_issues = 1
                    if (self.recovery or self.scan_issues or not self.identity_observation.complete) and not self._scan_presented:
                        self._scan_presented = True
                        self.show_recovery()
                if callback is not None:
                    self._notification = (callback, success, result)
                self.window.chat_quiescence_changed.emit()
                self.window._refresh_chat_panel_state()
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
            job = None
            if self._pending is not None and not self._capture_due and monotonic() >= self._due:
                job = ("backup", self._pending, None)
                self._pending = None
            elif self._jobs:
                job = self._jobs.pop(0)
            if job is not None:
                kind, data, callback = job
                def run():
                    success, result = False, None
                    try:
                        if kind == "backup":
                            result = EmergencyFiles(self._files_root,
                                publication=lambda commit: self._publish_current(data, commit)).publish(
                                    self.session, data[0], data[1])
                        elif kind == "scan":
                            observations = []
                            recovery, issues = EmergencyFiles(self._files_root).scan(self.session,
                                on_observation=observations.append)
                            result = (recovery, issues, observations[0])
                        elif kind == "export":
                            export_body(*data)
                        elif kind == "reconcile":
                            deadline = monotonic() + 5
                            observations = []
                            results = reconcile_groups(self._database, data,
                                files=EmergencyFiles(self._files_root), batch_deadline=deadline,
                                on_observation=observations.append)
                            result = (results, observations[0])
                        success = True
                    except (IdentityContextIncomplete, IdentityCorrespondenceConflict) as error:
                        result = error.observation
                    except Exception:
                        pass  # body/paths/raw exceptions never go to logs
                    self._result = (kind, data, callback, success, result)
                worker = Thread(target=run, name="puella-emergency-file", daemon=False)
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

    @_operation
    def show_recovery(self):
        self._thread()
        if self.recovery_dialog is None:
            dialog = QDialog(self.window)
            dialog.setWindowTitle("退避データの復旧")
            dialog.resize(640, 240)
            layout = QVBoxLayout(dialog)
            self.recovery_label = QLabel(dialog)
            self.recovery_label.setWordWrap(True)
            layout.addWidget(self.recovery_label)
            row = QHBoxLayout()
            self.review_button = QPushButton("本文を確認・コピー・書出し", dialog)
            self.compare_button = QPushButton("元のDBと照合する", dialog)
            self.review_button.clicked.connect(self.inspect_recovery)
            self.compare_button.clicked.connect(self.compare_recovery)
            for button in (self.review_button, self.compare_button):
                button.setAutoDefault(False)
                row.addWidget(button)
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

    def recovery_bodies(self):
        from app.services.unsaved_data_ux import BodySnapshot
        result = []
        for path, snapshot in self.recovery:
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
            self._render_recovery_status()
            self.compare_button.setEnabled(True)
            self.window._refresh_chat_panel_state()
        if not self._enqueue("reconcile", entries, complete):
            self.compare_button.setEnabled(True)

    def detach(self):
        if not self.settled:
            raise RuntimeError("emergency file worker remains")
        self._detached = True
        self._timer.stop()
