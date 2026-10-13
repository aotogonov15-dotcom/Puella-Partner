"""Pure helpers called exclusively by ConversationStore's existing QThread."""
from hashlib import sha256
import json


def prefix_evidence(connection, conversation_id):
    digest = sha256()
    prior_id, prior_seq = None, 0
    for row in connection.execute("SELECT * FROM turns WHERE conversation_id=? ORDER BY turn_seq", (conversation_id,)):
        digest.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode())
        prior_id, prior_seq = row[0], row[2]
    return dict(prior_id=prior_id, prior_seq=prior_seq, prefix_sha256=digest.hexdigest())


def capture_order(connection, conversation_id, revision, next_seq):
    return dict(revision=revision, next_seq=next_seq, **prefix_evidence(connection, conversation_id))


def validate_order(value):
    if value is None:
        return
    keys = {"revision", "next_seq", "prior_id", "prior_seq", "prefix_sha256", "materialization"}
    if (type(value) is not dict or set(value) != keys
            or any(type(value[k]) is not int or not 0 <= value[k] < 2**63 for k in ("revision", "next_seq", "prior_seq"))
            or value["revision"] < 1 or value["next_seq"] < 1
            or value["prior_seq"] >= value["next_seq"]
            or value["materialization"] not in ("UNCONFIRMED", "CONFIRMED", "PROVEN_NONCOMMIT")):
        raise ValueError("invalid original ordering evidence")
    from app.models.conversation import _validate_uuid_hex
    if value["prior_id"] is not None:
        _validate_uuid_hex(value["prior_id"], "prior_turn")
    if (value["prior_id"] is None) != (value["prior_seq"] == 0):
        raise ValueError("invalid predecessor")
    if type(value["prefix_sha256"]) is not str or len(value["prefix_sha256"]) != 64 or any(c not in "0123456789abcdef" for c in value["prefix_sha256"]):
        raise ValueError("invalid prefix digest")


def compare_entry(connection, entry, store_id):
    from app.services.emergency_files import initial_command, terminal_command, validate_entry
    from app.services.conversation_store import _classify_terminal
    from app.models.conversation_create import WriteStage
    from app.models.conversation_terminal import TerminalEvidence
    validate_entry(entry)
    target = entry["target"]
    if target is None and entry["kind"] != "turn":
        return "DRAFT", None
    if target is None or target["store"] != store_id:
        return "TARGET_MISMATCH", None
    parent = connection.execute("SELECT character_id,state FROM conversations WHERE conversation_id=?", (target["conversation"],)).fetchone()
    if parent != (target["character"], "LIVE"):
        return "TARGET_MISMATCH", None
    if entry["kind"] != "turn":
        return "DRAFT", None
    initial = initial_command(entry["initial"])
    row = connection.execute("SELECT conversation_id,user_text,user_utf8_bytes,accepted_at_us,context_policy_version,persona_sha256,status,turn_seq FROM turns WHERE turn_id=?", (initial.turn_id.value,)).fetchone()
    if row is None:
        return "ABSENT", None
    if row[:6] != (initial.conversation_id.value, initial.user_text, initial.user_utf8_bytes, initial.accepted_at_us, initial.context_policy_version, initial.persona_sha256):
        return "CONFLICT", row[7]
    if entry.get("order") is not None and row[7] != entry["order"]["next_seq"]:
        return "ORDER_CONFLICT", row[7]
    if row[6] == "PENDING":
        return "PENDING", row[7]
    if entry["terminal"] is None:
        return "DB_ALREADY_SAVED", row[7]
    result, _, _ = _classify_terminal(connection, terminal_command(entry["terminal"]), "0"*32, "0"*32, store_id, WriteStage.PRECHECK, reconciliation=True)
    return ("DB_ALREADY_SAVED" if result.receipt.terminal_evidence is TerminalEvidence.CONFIRMED else "CONFLICT"), row[7]


def require_tail(connection, entry):
    target = entry["target"]
    row = connection.execute("SELECT MAX(turn_seq) FROM turns WHERE conversation_id=?", (target["conversation"],)).fetchone()
    seq = connection.execute("SELECT turn_seq FROM turns WHERE turn_id=?", (entry["initial"]["turn_id"],)).fetchone()
    if seq is None or row != seq:
        raise ValueError("recovery requires unresolved tail")


def require_absent_order(connection, entry):
    order = entry.get("order")
    validate_order(order)
    if (order is None or order["materialization"] != "PROVEN_NONCOMMIT" or entry["terminal"] is None
            or entry["terminal"]["terminal_state"] not in ("REJECTED", "CANCELLED")):
        raise ValueError("absence lacks original nonmaterialization evidence")
    cid = entry["target"]["conversation"]
    parent = connection.execute("SELECT revision,next_turn_seq FROM conversations WHERE conversation_id=?", (cid,)).fetchone()
    if parent != (order["revision"], order["next_seq"]) or prefix_evidence(connection, cid) != {k:order[k] for k in ("prior_id", "prior_seq", "prefix_sha256")}:
        raise ValueError("original ordering changed")
