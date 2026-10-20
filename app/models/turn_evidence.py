"""Validate detached C1C evidence before orchestration changes obligations.

A supplied pre-existing owner slot is latched at each positive contradiction
before constructing the typed exception. Mechanical validation failures do not
set that slot. No SQL, retry policy or runtime authority lives here. NOT_COMMITTED replay
confirms a logical commit; unavailable UNKNOWN history remains unavailable.
"""

from enum import Enum
from app.models.conversation_initial_v2 import INITIAL_COMMAND_TYPES

from app.models.conversation import PersistedTurn, Turn, TurnState
from app.models.conversation_create import AttemptDurability as D, WriteStage as S
from app.models.conversation_initial import (
    InitialEvidence as IE, InitialHistoryInput, InitialInterpretation as II,
    InitialObservation, InitialReason as IR, InitialReceipt, InitialResult, InitialTurnCommand,
    ParentObservation as P, TurnObservation as T,
)
from app.models.conversation_terminal import (
    TerminalEvidence as TE, TerminalInterpretation as TI, TerminalObservation,
    TerminalReason as TR, TerminalReceipt, TerminalResult,
)
from app.models.storage_progress import StorageEvidenceMismatch as Mismatch, WriteFailureFacts, WriteFailureCategory


class HistoryRequirement(str, Enum):
    REQUIRED = "REQUIRED"
    CANONICALLY_UNAVAILABLE = "CANONICALLY_UNAVAILABLE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


def history_requirement(command, result):
    """The operation determines presence; no C1C path has optional history."""
    if type(command) not in INITIAL_COMMAND_TYPES:
        return HistoryRequirement.NOT_APPLICABLE
    r = result.receipt
    if r.attempt_durability is D.COMMITTED and r.interpretation is II.NEW_COMMIT:
        return HistoryRequirement.REQUIRED
    return HistoryRequirement.CANONICALLY_UNAVAILABLE


def validate_turn_result_agreement(result, other, *, mismatch_state=None):
    """All receipt/observation facts and the exact original history must agree.

    This compares evidence for one physical attempt, never later inspection
    evidence for the same logical operation. Full commands remain owner-held.
    """
    if (type(result) is not type(other) or result != other
            or (type(result) is InitialResult
                and getattr(result, "history_input", None) is not getattr(other, "history_input", None))):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("conflicting result sources for exact attempt")


def validate_turn_receipt(command, receipt, owner_session_id, attempt_id=None, *, mismatch_state=None,
                          admission_rejected=False):
    initial = type(command) in INITIAL_COMMAND_TYPES
    expected = InitialReceipt if initial else TerminalReceipt
    # A typed admission rejection can authoritatively observe a different
    # store identity without claiming that target was accessed or committed.
    binding_rejection = (admission_rejected and type(receipt) is expected
                         and receipt.reason is (IR.STORE_ID_MISMATCH if initial else TR.STORE_ID_MISMATCH)
                         and receipt.stage is S.ADMISSION and receipt.attempt_durability is D.NOT_COMMITTED
                         and receipt.interpretation is (II.REJECTED if initial else TI.REJECTED)
                         and (receipt.initial_evidence if initial else receipt.terminal_evidence)
                             is (IE.UNDETERMINED if initial else TE.UNDETERMINED)
                         and type(receipt.actual_store_id) is str and len(receipt.actual_store_id) == 32
                         and all(c in "0123456789abcdef" for c in receipt.actual_store_id))
    common = ("kind", "logical_identity", "expected_store_id", "conversation_id", "character_id", "turn_id")
    specific = (("accepted_at_us", "user_utf8_bytes", "context_policy_version", "persona_sha256") if initial else
                ("terminal_op_id", "terminal_state", "terminal_at_us", "reason_code", "assistant_utf8_bytes", "context_sha256"))
    if (type(receipt) is not expected or receipt.owner_session_id != owner_session_id
            or (attempt_id is not None and receipt.attempt_id != attempt_id)
            or type(receipt.attempt_id) is not str or len(receipt.attempt_id) != 32
            or any(c not in "0123456789abcdef" for c in receipt.attempt_id)
            or type(receipt.logical_identity) is not tuple or len(receipt.logical_identity) != 2
            or any(type(actual) is not type(wanted) for actual, wanted in
                   zip(receipt.logical_identity, command.logical_identity))
            or any(type(getattr(receipt, n)) is not type(getattr(command, n))
                   or getattr(receipt, n) != getattr(command, n) for n in common + specific)
            or (receipt.actual_store_id is not None and receipt.actual_store_id != command.expected_store_id
                and not binding_rejection)):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("receipt provenance mismatch")


def validate_initial_history(command, result, history, *, mismatch_state=None):
    """Both the original wrapper and an explicit handoff must agree exactly."""
    receipt = result.receipt
    if (type(history) is not InitialHistoryInput or history is not result.history_input
            or receipt.attempt_durability is not D.COMMITTED or receipt.stage is not S.COMMIT_CONFIRMED
            or receipt.interpretation is not II.NEW_COMMIT
            or history.attempt_id != receipt.attempt_id or history.store_id != command.expected_store_id
            or history.conversation_id != command.conversation_id or history.character_id != command.character_id
            or history.turn_id != command.turn_id or type(history.turn_seq) is not int
            or history.turn_seq != receipt.confirmed_turn_seq
            or type(history.history_upper_seq) is not int or history.history_upper_seq != history.turn_seq - 1
            or type(history.snapshot_revision) is not int or not 1 <= history.snapshot_revision <= 2**63 - 1
            or history.persona_sha256 != command.persona_sha256
            or history.context_policy_version != command.context_policy_version
            or type(history.prior_turns) is not tuple or len(history.prior_turns) > 12
            or any(not isinstance(row, PersistedTurn) or not isinstance(row.turn, Turn)
                   or row.turn.conversation_id != command.conversation_id
                   or type(row.turn.turn_seq) is not int or not 1 <= row.turn.turn_seq < history.turn_seq
                   or row.turn.state is not TurnState.SUCCEEDED
                   or type(row.user_text) is not str or type(row.assistant_text) is not str
                   or not row.user_text or not row.assistant_text for row in history.prior_turns)
            or any(left.turn.turn_seq >= right.turn.turn_seq
                   for left, right in zip(history.prior_turns, history.prior_turns[1:]))):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("original history provenance mismatch")


def validate_turn_result(command, result, *, reconciliation=False, mismatch_state=None):
    initial = type(command) in INITIAL_COMMAND_TYPES
    expected = InitialResult if initial else TerminalResult
    observation_type = InitialObservation if initial else TerminalObservation
    if (type(result) is not expected or type(result.observation) is not observation_type
            or type(result.receipt) is not (InitialReceipt if initial else TerminalReceipt)):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("result/observation type mismatch")
    r, o = result.receipt, result.observation
    evidence = r.initial_evidence if initial else r.terminal_evidence
    if (type(r.attempt_durability) is not D or type(r.stage) is not S
            or type(evidence) is not (IE if initial else TE)
            or type(r.interpretation) is not (II if initial else TI)
            or type(r.reason) is not (IR if initial else TR)
            or type(o.parent) is not P or type(o.turn) is not T
            or (r.failure is not None and (type(r.failure) is not WriteFailureFacts
                                          or type(r.failure.category) is not WriteFailureCategory))):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("untyped evidence bundle")
    confirmed, undetermined = (IE.CONFIRMED, IE.UNDETERMINED) if initial else (TE.CONFIRMED, TE.UNDETERMINED)
    interpretation, reason = (II, IR) if initial else (TI, TR)
    if ((o.parent is not P.NOT_OBSERVED or o.turn is not T.NOT_OBSERVED)
            and r.actual_store_id != command.expected_store_id):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("observation lacks verified store binding")
    if reconciliation and r.stage not in (S.PRECHECK, S.TRANSACTION_ACTIVE):
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        raise Mismatch("inspection claims mutation progress")
    observed_turn = o.turn not in (T.NOT_OBSERVED, T.ABSENT)
    commit = r.attempt_durability is D.COMMITTED
    replay = r.reason is reason.EXACT_REPLAY
    if commit or replay or evidence is confirmed or r.interpretation in (interpretation.NEW_COMMIT, interpretation.EXACT_PRIOR_COMMIT):
        valid = (evidence is confirmed and r.actual_store_id == command.expected_store_id
                 and o.parent is P.LIVE and observed_turn)
        if commit:
            valid &= (not reconciliation and r.stage is S.COMMIT_CONFIRMED
                      and r.reason is reason.NEW_COMMIT and r.interpretation is interpretation.NEW_COMMIT
                      and o.turn is (T.PENDING if initial else T(command.terminal_state.value)))
        else:
            valid &= (r.attempt_durability is D.NOT_COMMITTED and replay
                      and r.stage in (S.PRECHECK, S.TRANSACTION_ACTIVE)
                      and r.interpretation is interpretation.EXACT_PRIOR_COMMIT
                      and (initial or o.turn is T(command.terminal_state.value)))
        if not valid:
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("inconsistent logical commit bundle")
    elif r.attempt_durability is D.UNKNOWN:
        unknown_reasons = (reason.COMMIT_UNKNOWN, reason.PHYSICAL_SETTLEMENT_FAILED)
        if reconciliation:
            unknown_reasons += (reason.RECOVERY_REQUIRED, reason.RECOVERY_BLOCKED)
        if (evidence is not undetermined or r.interpretation is not interpretation.UNRESOLVED
                or r.reason not in unknown_reasons
                or r.stage is S.COMMIT_CONFIRMED or o.parent is not P.NOT_OBSERVED or o.turn is not T.NOT_OBSERVED):
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("inconsistent unknown bundle")
    else:
        if r.stage is S.COMMIT_CONFIRMED or r.reason in (reason.NEW_COMMIT, reason.COMMIT_UNKNOWN, reason.PHYSICAL_SETTLEMENT_FAILED):
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("noncommit contradicts write stage/reason")
        if evidence is (IE.IDENTITY_CONFLICT if initial else TE.OPERATION_CONFLICT):
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("durable identity/payload conflict")
        if r.reason in (reason.OWNER_MISMATCH, reason.STORE_ID_MISMATCH):
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("durable target ownership mismatch")
        if evidence is (IE.ABSENT_AT_OBSERVATION if initial else TE.ABSENT_AT_OBSERVATION):
            valid = (reconciliation and r.interpretation is interpretation.ABSENCE_CONFIRMED
                     and r.reason is reason.ABSENCE_CONFIRMED and o.parent is P.LIVE and o.turn is T.ABSENT)
        elif not initial and evidence is TE.PENDING_AT_OBSERVATION:
            valid = (reconciliation and r.interpretation is TI.PENDING_OBSERVED
                     and r.reason is TR.PENDING_OBSERVED and o.parent is P.LIVE and o.turn is T.PENDING)
        elif evidence is undetermined:
            if r.reason in (reason.RECOVERY_REQUIRED, reason.RECOVERY_BLOCKED, reason.SQLITE_PROVEN_NONCOMMIT):
                valid = (r.interpretation in (interpretation.UNRESOLVED, interpretation.REJECTED)
                         and o.parent is P.NOT_OBSERVED and o.turn is T.NOT_OBSERVED)
                if r.reason is reason.SQLITE_PROVEN_NONCOMMIT:
                    valid &= r.interpretation is interpretation.REJECTED
            elif r.reason is reason.PARENT_DELETED:
                valid = (r.interpretation is interpretation.REJECTED and o.parent is P.DELETED and o.turn is T.ABSENT
                         and r.stage in (S.PRECHECK, S.TRANSACTION_ACTIVE))
            elif r.reason is reason.PARENT_ABSENT:
                valid = (r.interpretation is interpretation.REJECTED and o.parent is P.ABSENT and o.turn is T.ABSENT
                         and r.stage in (S.PRECHECK, S.TRANSACTION_ACTIVE))
            elif r.reason in (reason.ADMISSION_CLOSED, reason.DUPLICATE_UNRESOLVED):
                valid = (r.interpretation is interpretation.REJECTED and r.stage is S.ADMISSION
                         and o.parent is P.NOT_OBSERVED and o.turn is T.NOT_OBSERVED)
            elif r.reason is reason.INVALID_COMMAND:
                valid = (r.interpretation is interpretation.REJECTED and
                         ((r.stage is S.ADMISSION and o.parent is P.NOT_OBSERVED and o.turn is T.NOT_OBSERVED)
                          or (not initial and r.stage is S.TRANSACTION_ACTIVE and o.parent is P.LIVE and o.turn is T.PENDING)))
            elif r.reason in ((IR.SEQ_EXHAUSTED, IR.REVISION_EXHAUSTED, IR.MUTATION_CLOCK_INVALID) if initial else
                              (TR.REVISION_EXHAUSTED, TR.MUTATION_CLOCK_INVALID)):
                valid = (r.interpretation is interpretation.REJECTED and r.stage is S.TRANSACTION_ACTIVE
                         and o.parent is P.LIVE and o.turn is (T.ABSENT if initial else T.PENDING))
            elif not initial and r.reason is TR.TARGET_ABSENT:
                valid = (r.interpretation is TI.REJECTED and o.parent is P.LIVE and o.turn is T.ABSENT
                         and r.stage in (S.PRECHECK, S.TRANSACTION_ACTIVE))
            else:
                valid = False
        else:
            valid = False
        if not valid:
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("inconsistent noncommit observation bundle")
    if initial:
        if not hasattr(result, "history_input"):
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("missing history availability evidence")
        if evidence is IE.CONFIRMED:
            if (type(r.confirmed_turn_seq) is not int or not 1 <= r.confirmed_turn_seq < 2**63 - 1
                    or type(r.history_upper_seq) is not int or r.history_upper_seq != r.confirmed_turn_seq - 1):
                if mismatch_state is not None:
                    mismatch_state.evidence_mismatch = True
                raise Mismatch("confirmed sequence mismatch")
        elif r.confirmed_turn_seq is not None or r.history_upper_seq is not None:
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("unconfirmed sequence")
        requirement = history_requirement(command, result)
        history = getattr(result, "history_input", None)
        if requirement is HistoryRequirement.REQUIRED:
            # Missing slots and None are missing mandatory evidence, not a
            # preparation failure or canonically unavailable volatile history.
            validate_initial_history(command, result, history, mismatch_state=mismatch_state)
        elif history is not None:
            if mismatch_state is not None:
                mismatch_state.evidence_mismatch = True
            raise Mismatch("original history is unavailable for this result")
    return history_requirement(command, result)
