"""Approval preview, immutable wire plan, non-refundable slots and secret ownership."""
from dataclasses import FrozenInstanceError, replace
from datetime import date
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from app.llm.responses import LLMFailure
from app.s4.budget import Reservation, TrialBudget
from app.s4.credentials import SessionCredentials, prepare_live_trial
from app.s4.plan import TrialFailure, TrialPlan


@pytest.fixture
def plan():
    return TrialPlan()


def test_preview_is_complete_synthetic_and_never_a_live_grant(plan):
    preview = plan.preview(date(2026, 11, 3))
    assert preview['live_ready'] is False and preview['live_gate'] == 'CLOSED'
    assert preview['plan_sha256'] == plan.fingerprint
    assert preview['max_posts'] == 2 and preview['cap_usd'] == '0.05'
    assert preview['model'] == 'gpt-4.1-mini' and preview['model_deprecated']
    assert preview['model_shutdown_on'] == '2027-01-14'
    assert preview['input_token_count_verified'] is False
    assert preview['estimated_total_usd'] == '0.0018432'
    assert preview['estimate_is_billing_hard_cap'] is False
    for i, item in enumerate(preview['requests']):
        assert item['body'] == json.loads(plan.body(i))
        assert item['body']['input'] == [{'role':'user','content':plan.inputs[i]}]
        assert item['instructions_plus_input_utf8_bytes'] <= 1024
        assert 'timeout' not in item['body'] and 'Authorization' not in item['body']
    assert 'credential' not in repr(preview['requests']).lower()


def test_stale_price_has_explicit_blocker_and_shutdown_is_rejected(plan):
    assert 'refresh_model_and_price_information' in plan.preview(date(2026, 11, 11))['live_blockers']
    plan.validate(date(2027, 1, 13))
    with pytest.raises(TrialFailure, match='expired'):
        plan.validate(date(2027, 1, 14))
    with pytest.raises(TrialFailure, match='expired'):
        plan.validate(date(2026, 11, 2))


@pytest.mark.parametrize('changes', [
    {'model':'gpt-6-luna'}, {'inputs':('different','different')}, {'instructions':'different'},
    {'max_posts':3}, {'max_posts':True}, {'cap_usd':Decimal('1')}, {'cap_usd':.05},
    {'input_token_budget':1}, {'input_usd_per_million':Decimal('0')},
    {'output_usd_per_million':Decimal('NaN')}, {'shutdown_on':date(2028,1,1)},
])
def test_unreviewed_plan_mutations_are_rejected(plan, changes):
    with pytest.raises(TrialFailure):
        replace(plan,**changes).validate(date(2026,11,3))


def test_plan_snapshot_is_frozen(plan):
    with pytest.raises(FrozenInstanceError):
        plan.model = 'different'


@pytest.mark.parametrize('changes', [
    {'character_id':'foreign'}, {'character_name':'foreign'}, {'persona':'changed'},
    {'user':'changed'}, {'history':(('old','reply'),)}, {'provider':'fake'},
    {'max_output_bytes':1}, {'llm_settings':replace(TrialPlan().settings,max_output_tokens=65)},
])
def test_runtime_request_must_match_preview(plan, changes):
    assert not plan.matches(replace(plan.request(0), **changes),0)
    assert plan.matches(replace(plan.request(0),generation='runtime-id',conversation_id='runtime-db-id'),0)


def test_reservation_precedes_post_and_second_needs_saved_closed_confirmation(plan):
    budget = TrialBudget(plan)
    first = budget.reserve(0,plan.request(0))
    assert budget.reserved_count == 1 and budget.post_attempt_count == 0
    with pytest.raises(TrialFailure):
        budget.reserve(1,plan.request(1))
    with pytest.raises(TrialFailure):
        budget.confirm_first_saved_and_closed()
    budget.before_post(first,plan.body(0))
    budget.confirm_first_saved_and_closed()
    second = budget.reserve(1,plan.request(1))
    budget.before_post(second,plan.body(1))
    assert budget.summary()['estimated_reserved_usd'] == '0.0018432'
    with pytest.raises(TrialFailure):
        budget.reserve(2,plan.request(0))
    assert budget.reserved_count == budget.post_attempt_count == 2


@pytest.mark.parametrize('reason',['provider','stopped','persistence','unconfirmed','closed','expired'])
def test_failed_cancelled_unknown_attempts_never_refund_or_reopen_slots(plan,reason):
    budget=TrialBudget(plan)
    first=budget.reserve(0,plan.request(0))
    budget.before_post(first,plan.body(0))
    budget.halt(reason)
    with pytest.raises(TrialFailure): budget.reserve(0,plan.request(0))
    with pytest.raises(TrialFailure): budget.reserve(1,plan.request(1))
    assert budget.summary()['reserved_posts']==1
    assert budget.summary()['estimated_reserved_usd']=='0.0009216'


@pytest.mark.parametrize('fault',['duplicate','forged','body'])
def test_duplicate_forged_or_changed_post_is_blocked_and_halts(plan,fault):
    budget=TrialBudget(plan)
    first=budget.reserve(0,plan.request(0))
    value=first
    body=plan.body(0)
    if fault=='duplicate': budget.before_post(first,body)
    if fault=='forged': value=Reservation(first.index,first.digest)
    if fault=='body': body=body+b' '
    with pytest.raises(TrialFailure): budget.before_post(value,body)
    assert budget.summary()['halted']
    assert budget.post_attempt_count==(1 if fault=='duplicate' else 0)


def test_parallel_slot_and_http_attempt_reservation_each_allow_one(plan):
    budget=TrialBudget(plan)
    def reserve(_):
        try: return budget.reserve(0,plan.request(0))
        except TrialFailure: return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        reserved=[v for v in pool.map(reserve,range(16)) if v is not None]
    assert len(reserved)==1
    def post(_):
        try: budget.before_post(reserved[0],plan.body(0)); return True
        except TrialFailure: return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(post,range(16)))==1
    assert budget.reserved_count==budget.post_attempt_count==1


def test_session_secret_is_redacted_copies_are_bounded_and_close_clears_source():
    source=SessionCredentials('synthetic-private-session-token')
    first,second=source(),source()
    assert 'synthetic-private' not in repr(source)+str(source)
    assert first is not second and first.authorization_header()==second.authorization_header()
    first.clear()
    assert second.authorization_header().endswith('synthetic-private-session-token')
    with pytest.raises(LLMFailure,match='authentication'):source()
    source.close()
    assert not source._buffer
    with pytest.raises(LLMFailure,match='authentication'):source()
    second.clear()


def test_live_preparation_checks_gate_before_plan_prompt_or_environment(monkeypatch):
    import os
    class ForbiddenPlan:
        def __getattribute__(self,name): raise AssertionError('plan evaluated before gate')
    def forbidden(*args,**kwargs):raise AssertionError('secret acquisition prohibited')
    monkeypatch.setattr(os._Environ,'get',forbidden)
    monkeypatch.setattr(os._Environ,'__getitem__',forbidden)
    with pytest.raises(LLMFailure,match='not_authorized'):
        prepare_live_trial(ForbiddenPlan(),credential_prompt=forbidden)


def test_masked_dialog_clears_text_and_transfers_source_once(qapp):
    from PySide6.QtWidgets import QDialog,QLineEdit
    from app.s4.credential_dialog import SessionCredentialDialog
    dialog=SessionCredentialDialog()
    assert dialog.key_edit.echoMode()==QLineEdit.Password
    dialog.key_edit.setText('synthetic-dialog-token')
    dialog.accept()
    assert dialog.result()==QDialog.Accepted and dialog.key_edit.text()==''
    assert not dialog.key_edit.isUndoAvailable()
    source=dialog.take_source()
    assert source is not None and dialog.take_source() is None
    credential=source()
    assert credential.authorization_header()=='Bearer synthetic-dialog-token'
    credential.clear();source.close();dialog.deleteLater()


def test_masked_dialog_invalid_and_cancel_are_generic_and_clear(qapp):
    from app.s4.credential_dialog import SessionCredentialDialog
    dialog=SessionCredentialDialog()
    dialog.key_edit.setText('synthetic private invalid token')
    dialog.accept()
    assert dialog.key_edit.text()=='' and 'synthetic' not in dialog.error_label.text()
    dialog.key_edit.setText('synthetic-pending-token')
    dialog.reject()
    assert dialog.key_edit.text()=='' and dialog.take_source() is None
    dialog.deleteLater()


def test_live_dialog_entry_refuses_before_constructing_dialog(monkeypatch):
    from app.s4 import credential_dialog
    def forbidden(*args,**kwargs):raise AssertionError('dialog must not be constructed')
    monkeypatch.setattr(credential_dialog,'SessionCredentialDialog',forbidden)
    with pytest.raises(LLMFailure,match='not_authorized'):
        credential_dialog.request_live_session_credentials()
