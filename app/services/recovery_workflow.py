"""Serial file-worker orchestration. All SQL and logical ownership stay in Store/core."""
import json
from pathlib import Path
from time import time_ns
from uuid import uuid4

from app.models.recovery import RecoveryAction
from app.services.emergency_disposition import FINAL, state_key, state_records, publish_disposition
from app.services.emergency_files import EmergencyFiles, encode


def mapped_entry(context, path, entry):
    if entry["kind"] != "input" or entry["state"] != "ACCEPTED_WAIT":
        return entry
    owner_session = next(v["session"] for p, v in context.records if p == path)
    matches = [e for p, v in context.records if v["session"] == owner_session for e in v["entries"]
        if e["kind"] == "turn" and e["request"]["request_id"] == entry["request"]["request_id"]
        and e["target"] == entry["target"] and e["user"] == entry["user"]
        and e["initial"]["accepted_at_us"] == entry["request"]["accepted_at_us"]]
    if not matches:
        return entry
    # Correspondence was checked by files.read; choose legitimate frozen progression.
    return next((e for e in reversed(matches) if e["terminal"] is not None), matches[-1])


def interrupt_value(entry):
    initial = entry["initial"]
    return dict(expected_store_id=initial["expected_store_id"], conversation_id=initial["conversation_id"],
        character_id=initial["character_id"], turn_id=initial["turn_id"], terminal_op_id=uuid4().hex,
        terminal_state="INTERRUPTED", terminal_at_us=max(time_ns()//1000, initial["accepted_at_us"]),
        reason_code="unclean_exit", assistant_text=None, assistant_utf8_bytes=None,
        context_sha256=entry["terminal"]["context_sha256"] if entry["terminal"] is not None else None)


def submit_and_wait(core, record):
    submission = record["submission"]
    if not submission.accepted:
        try:
            core.submit_recovery(record)
        except BaseException:
            if not submission.accepted:
                core.cancel_unaccepted_recovery(record)
                raise
    # GUI continues to drive ordinary physical progress. No GUI or Store waits
    # for this worker, and Future completion alone is never the return evidence.
    while not submission.returned.wait(.05):
        pass
    if record["store"].phase.value == "FAILED":
        record["store"].close()  # mandatory settlement; no GUI/native cleanup here
    return record["store"].collect_recovery(submission, record["token"])


def confirm_again(backup, record, entry, source, action):
    """Retain the exact read submission across notification/publication loss."""
    pending = record.get("confirmation")
    if pending is not None and pending.result is not None and pending.result.code == "UNKNOWN":
        pending.store.close()
        pending.store.collect_recovery(pending, record["token"], acknowledge=True)
        pending = None  # fresh read on the replacement session, never a write retry
    if pending is None:
        store = backup.product.core.preparation_store
        pending = store.prepare_recovery(action, entry, record["token"], source_entry=source)
        pending.auxiliary = record["submission"].auxiliary
        pending.source_authorization = record["token"]
        record["confirmation"] = pending
    if not pending.accepted:
        try:
            pending.store.submit_recovery(pending)
        except BaseException:
            if not pending.accepted:
                record.pop("confirmation", None)
                pending.payload = pending.source_payload = b""
                raise
    pending.returned.wait()
    if pending.store.phase.value == "FAILED":
        pending.store.close()
    return pending.store.collect_recovery(pending, record["token"], acknowledge=True)


def operate(backup, refs, action, *, automatic=False, progress=None):
    files = EmergencyFiles(backup._files_root)
    outcomes = [] if progress is None else progress
    with files.locked():
        context = files.identity_context()
        if not context.observation.complete or context.observation.issues:
            raise ValueError("incomplete recovery inventory")
        for path_name, source in refs:
            path = Path(path_name)
            files.read(path)  # complete correspondence validation before accepting anything
            records = state_records(files)
            prior = records.get(state_key(path, source))
            entry = mapped_entry(context, path, source)
            operation = action
            if automatic and prior is not None and prior["state"] == "ABANDON_AUTHORIZED":
                if prior["authorized_session"] != backup.session:
                    operation = RecoveryAction.INTERRUPT
            if prior is not None and prior["state"] in FINAL:
                operation = (RecoveryAction.CHECK_INTERRUPTION if prior["state"] == "ABANDONED" and prior["interruption"] is not None else RecoveryAction.CHECK)
            record = backup.product.core.prepare_recovery(operation, entry, source_entry=source)
            try:
                backup.product.core.seal_recovery(record, files, path, source)
            except BaseException:
                backup.product.core.cancel_unaccepted_recovery(record)
                raise
            if operation in (RecoveryAction.INTERRUPT, RecoveryAction.CHECK_INTERRUPTION):
                if prior is None or prior["interruption"] is None:
                    raise ValueError("missing durable interruption consent")
                record["submission"].auxiliary = encode(prior["interruption"])
            if operation is RecoveryAction.RESTORE and (prior is None or prior["state"] not in ("RESTORE_PENDING", "DB_CONFIRMED")):
                try:
                    prior = publish_disposition(files, path, source, "RESTORE_PENDING",
                        expected_generation=0 if prior is None else prior["generation"],
                        authorized_session=backup.session)
                except BaseException:
                    if not record["submission"].accepted:
                        backup.product.core.cancel_unaccepted_recovery(record)
                    raise
            result = submit_and_wait(backup.product.core, record)
            if result.code in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED"):
                check_action = RecoveryAction.CHECK_INTERRUPTION if operation in (RecoveryAction.INTERRUPT, RecoveryAction.CHECK_INTERRUPTION) else RecoveryAction.CHECK
                current = confirm_again(backup, record, entry, source, check_action)
                record.pop("confirmation", None)
                valid = (current.code == "DB_ALREADY_SAVED" if result.code in ("RESTORED", "DB_ALREADY_SAVED")
                         else current.code in ("ABSENT", "DRAFT", "ABANDONED"))
                if not valid:
                    outcomes.append((record, result, False, "NEEDS_REVIEW"))
                    continue
                if result.code in ("RESTORED", "DB_ALREADY_SAVED") and (prior is None or prior["state"] not in FINAL | {"DB_CONFIRMED"}):
                    prior = publish_disposition(files, path, source, "DB_CONFIRMED",
                        expected_generation=0 if prior is None else prior["generation"],
                        authorized_session=backup.session)
            final_state = result.code if result.code in FINAL or result.code == "ABANDON_AUTHORIZED" else "NEEDS_REVIEW"
            if prior is not None and prior["state"] in FINAL:
                expected = "DB_ALREADY_SAVED" if prior["state"] in ("RESTORED", "DB_ALREADY_SAVED") else "ABSENT"
                valid = result.code in (expected, "RESTORED") or prior["state"] == "ABANDONED" and result.code in ("DRAFT", "DB_ALREADY_SAVED", "ABANDONED")
                final_state = prior["state"] if valid else "NEEDS_REVIEW"
                if not valid:
                    outcomes.append((record, result, False, "NEEDS_REVIEW"))
                    continue  # immutable final metadata is not permission to ignore DB drift
            if automatic and result.code == "PENDING" and prior is not None and prior["state"] == "ABANDON_AUTHORIZED":
                final_state = "ABANDON_AUTHORIZED"
            generation = 0 if prior is None else prior["generation"]
            interruption = (prior["interruption"] if prior is not None else None)
            if final_state == "ABANDON_AUTHORIZED" and interruption is None:
                interruption = interrupt_value(entry)
            if prior is None or prior["state"] != final_state:
                prior = publish_disposition(files, path, source, final_state, expected_generation=generation,
                    interruption=interruption, authorized_session=backup.session)
            record["disposition"] = prior
            outcomes.append((record, result, True, final_state))
    return tuple(outcomes)
